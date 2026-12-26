"""Workspace Memory file persistence, matching, history and bounded rendering."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import unicodedata
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

from core.memory import _revert_journal as journal
from core.memory._definitions import (
    _BULLET_PREFIX,
    _EMPTY_SCOPE_TEXT,
    _INTERNAL_WRITER,
    _LOGGER,
    _MAX_ENTRY_LENGTH,
    _MAX_SCOPE_BUDGET,
    _PROMPT_CUT_CONDITIONS,
    _PROMPT_CUT_LIST_HINT,
    _PROMPT_CUT_NOTICE,
    _WHITESPACE_PATTERN,
    MEMORY_PROMPT_MODE_SCOPES,
    MEMORY_SCOPE_LABELS,
    PERSONAL_MEMORY_SCOPES,
    MemoryBudgetError,
    MemoryEntry,
    MemoryError,
    MemoryImportResult,
    MemoryInputError,
    MemoryMatchError,
    MemoryPromptMode,
    MemoryRevertError,
    MemoryRevertIncompleteError,
    MemoryRevertResult,
    MemoryScope,
    MemoryTextChange,
    MemoryWriter,
    memory_file,
    validate_memory_prompt_mode,
    validate_memory_scope,
)
from core.memory._files import (
    _decode_entries,
    _encode_entries,
    _identity,
    _read_entries,
    _read_file,
    _revert_file,
    _scope_states,
    _workspace_identity,
    _write_memory_file,
    _write_scopes,
)
from core.memory._history import (
    MemoryChange,
    MemoryHistory,
    MemoryRevision,
    diff_entries,
    later_touches,
    revert_revisions,
    state_at,
)
from core.memory._revision_links import MemoryRevisionLinks
from core.tools.file_state import FileRead
from core.utils.atomic import sync_directory
from core.utils.ids import is_safe_id, new_id
from core.utils.log_conditions import LoggedConditions

if TYPE_CHECKING:
    from core.external_history import ExternalMemory

_UNREADABLE_PROMPT_FILES = LoggedConditions()


class FilePinnedMemoryBackend:
    """Store pinned memory entries in USER.md and MEMORY.md workspace files.

    With a :class:`MemoryHistory`, every change of an Agent's entries is also
    recorded there: mutations by their writer, and changes made to the files
    outside this backend as ``external`` revisions noticed on the next Memory
    operation for that Agent. An ordinary mutation tolerates history failure.
    A revert leaves an intent until its effects and history have settled.
    """

    # Tool calls in one assistant turn run concurrently (and the memory handler runs
    # in a worker thread), so two mutations to the same file would otherwise read the
    # same starting list and the last writer would clobber the other's entry — a silent
    # lost update that os.replace's atomicity does not prevent. Serialize the
    # read-modify-write per file, process-wide and keyed by canonical path so every
    # backend instance shares the same lock for a given file.
    _file_locks: ClassVar[dict[str, threading.Lock]] = {}
    _file_locks_guard: ClassVar[threading.Lock] = threading.Lock()

    def __init__(
        self,
        history: MemoryHistory | None = None,
        *,
        project: bool = False,
    ) -> None:
        self._history = history
        self._project = project
        self._scopes: tuple[MemoryScope, ...] = ("project",) if project else PERSONAL_MEMORY_SCOPES

    def _writer_owner(self, writer: MemoryWriter) -> str | None:
        return writer.project_id if self._project else writer.agent_id

    @classmethod
    def _file_lock(cls, path: Path) -> threading.Lock:
        key = os.path.normcase(os.path.abspath(os.fspath(path)))
        with cls._file_locks_guard:
            lock = cls._file_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                cls._file_locks[key] = lock
            return lock

    def list_entries(self, workspace: Path, scope: MemoryScope) -> list[MemoryEntry]:
        validated_scope = validate_memory_scope(scope)
        entries = _read_entries(self._path(workspace, validated_scope))
        return _memory_entries(validated_scope, entries)

    def list_entries_with_version(
        self, workspace: Path, scope: MemoryScope, owner_id: str
    ) -> tuple[list[MemoryEntry], str]:
        path = self._path(workspace, scope)
        with self._file_lock(path):
            entries, version = self._entry_snapshot(path, scope, owner_id)
        return _memory_entries(scope, entries), version

    def _entry_snapshot(
        self, path: Path, scope: MemoryScope, owner_id: str | None
    ) -> tuple[list[str], str]:
        opened: list[os.stat_result] = []
        content = _read_file(path, on_status=opened.append)
        entries = _decode_entries(path, content)
        head: int | None = 0
        if self._history is not None:
            try:
                head = self._history.latest_scope_mutation(owner_id, scope)
            except MemoryError as error:
                _log_history_failure("unavailable to the Memory editor", error)
                head = None
        identity = _identity(opened[0]) if opened else None
        digest = hashlib.sha256(f"{identity}:".encode("ascii"))
        digest.update(content or b"")
        return entries, f"{digest.hexdigest()}:{head if head is not None else '?'}"

    def add_entry(
        self,
        workspace: Path,
        scope: MemoryScope,
        content: str,
        *,
        writer: MemoryWriter = _INTERNAL_WRITER,
    ) -> MemoryEntry:
        validated_scope = validate_memory_scope(scope)
        normalized = _normalize_entry_content(content)
        path = self._path(workspace, validated_scope)
        with self._mutation_lock(path, writer):
            entries = self._read_synced(path, validated_scope, writer)
            if normalized in entries:
                existing_index = entries.index(normalized) + 1
                return MemoryEntry(
                    existing_index,
                    validated_scope,
                    normalized,
                    unchanged=True,
                    usage=_scope_usage(validated_scope, entries),
                )

            before = list(entries)
            entries.append(normalized)
            _enforce_scope_budget(validated_scope, entries, _total(before))
            revision = self._commit(path, validated_scope, "added", before, entries, writer)
            return MemoryEntry(
                len(entries),
                validated_scope,
                normalized,
                revision,
                usage=_scope_usage(validated_scope, entries),
            )

    def add_entries(
        self,
        workspace: Path,
        scope: MemoryScope,
        contents: Sequence[str],
        *,
        writer: MemoryWriter = _INTERNAL_WRITER,
        source_document: ExternalMemory | None = None,
    ) -> MemoryImportResult:
        """Add reviewed imported facts atomically, preserving existing entries."""
        validated_scope = validate_memory_scope(scope)
        path = self._path(workspace, validated_scope)
        normalized = list(dict.fromkeys(_normalize_entry_content(value) for value in contents))
        if source_document is not None and not is_safe_id(source_document.source):
            raise MemoryError("Invalid Memory source name")
        with self._mutation_lock(path, writer):
            before = self._read_synced(path, validated_scope, writer)
            after = [*before, *(value for value in normalized if value not in before)]
            _enforce_scope_budget(validated_scope, after, _total(before))
            source_path = None
            if source_document is not None:
                source_path = (
                    workspace
                    / "memory-sources"
                    / source_document.source
                    / f"{source_document.digest}.md"
                )
                # Keep the original before committing the selected facts. If the
                # Memory write fails, this inert source copy remains recoverable.
                _write_memory_file(source_path, source_document.original)
            revision = (
                self._commit(path, validated_scope, "added", before, after, writer)
                if after != before
                else None
            )
            entries = tuple(
                MemoryEntry(after.index(value) + 1, validated_scope, value, revision)
                for value in normalized
            )
            return MemoryImportResult(entries, source_path)

    def replace_entry(
        self,
        workspace: Path,
        scope: MemoryScope,
        entry_id: int,
        content: str,
        *,
        writer: MemoryWriter = _INTERNAL_WRITER,
        expected_scope_version: str | None = None,
    ) -> MemoryEntry:
        validated_scope = validate_memory_scope(scope)
        path = self._path(workspace, validated_scope)
        with self._mutation_lock(path, writer):
            entries = self._read_synced(path, validated_scope, writer, expected_scope_version)
            index = _entry_index(entry_id, entries)
            normalized = _normalize_entry_content(content)
            change = self._replace(path, validated_scope, entries, index, normalized, writer)
            return MemoryEntry(
                entries.index(normalized) + 1 if change.merged else entry_id,
                validated_scope,
                normalized,
                change.revision,
                merged_from=entry_id if change.merged else None,
            )

    def remove_entry(
        self,
        workspace: Path,
        scope: MemoryScope,
        entry_id: int,
        *,
        writer: MemoryWriter = _INTERNAL_WRITER,
        expected_scope_version: str | None = None,
    ) -> MemoryEntry:
        validated_scope = validate_memory_scope(scope)
        path = self._path(workspace, validated_scope)
        with self._mutation_lock(path, writer):
            entries = self._read_synced(path, validated_scope, writer, expected_scope_version)
            before = list(entries)
            index = _entry_index(entry_id, entries)
            removed = entries.pop(index)
            revision = self._commit(
                path, validated_scope, "removed", before, entries, writer, removed_index=index
            )
            return MemoryEntry(entry_id, validated_scope, removed, revision)

    def find_matches(self, workspace: Path, scope: MemoryScope, old_text: str) -> list[str]:
        """Return the entries of one scope that ``old_text`` identifies, changing nothing."""
        validated_scope = validate_memory_scope(scope)
        entries = _read_entries(self._path(workspace, validated_scope))
        return [entries[index] for index in match_memory_entries(entries, old_text)]

    def replace_matching(
        self,
        workspace: Path,
        scope: MemoryScope,
        old_text: str,
        content: str,
        *,
        writer: MemoryWriter = _INTERNAL_WRITER,
    ) -> MemoryTextChange:
        """Replace the single entry ``old_text`` identifies (see :func:`match_memory_entries`).

        Matching happens under the file lock, so a concurrent change cannot redirect
        the write. New text equal to another existing entry folds the replaced entry
        into it instead of leaving two identical entries.
        """
        validated_scope = validate_memory_scope(scope)
        path = self._path(workspace, validated_scope)
        normalized = _normalize_entry_content(content)
        with self._mutation_lock(path, writer):
            entries = self._read_synced(path, validated_scope, writer)
            index = _single_match(validated_scope, entries, old_text)
            return self._replace(path, validated_scope, entries, index, normalized, writer)

    def _replace(
        self,
        path: Path,
        scope: MemoryScope,
        entries: list[str],
        index: int,
        normalized: str,
        writer: MemoryWriter,
    ) -> MemoryTextChange:
        previous = entries[index]
        revision = None
        merged = normalized != previous and normalized in entries
        if normalized != previous:
            before = list(entries)
            if merged:
                entries.pop(index)
            else:
                entries[index] = normalized
            _enforce_scope_budget(scope, entries, _total(before))
            revision = self._commit(
                path,
                scope,
                "replaced",
                before,
                entries,
                writer,
                removed_index=index if merged else None,
            )
        return MemoryTextChange(
            scope, previous, normalized, revision, merged=merged, usage=_scope_usage(scope, entries)
        )

    def remove_matching(
        self,
        workspace: Path,
        scope: MemoryScope,
        old_text: str,
        *,
        writer: MemoryWriter = _INTERNAL_WRITER,
    ) -> MemoryTextChange:
        """Remove the single entry ``old_text`` identifies."""
        validated_scope = validate_memory_scope(scope)
        path = self._path(workspace, validated_scope)
        with self._mutation_lock(path, writer):
            entries = self._read_synced(path, validated_scope, writer)
            before = list(entries)
            index = _single_match(validated_scope, entries, old_text)
            removed = entries.pop(index)
            revision = self._commit(
                path, validated_scope, "removed", before, entries, writer, removed_index=index
            )
            return MemoryTextChange(
                validated_scope,
                removed,
                None,
                revision,
                usage=_scope_usage(validated_scope, entries),
            )

    def history(
        self, workspace: Path, agent_id: str, *, sync_scope: MemoryScope | None = None
    ) -> list[MemoryRevision]:
        """Return every revision of the Agent's Memory, oldest first.

        Observe outside edits for the requested scopes, retaining the owner's
        complete log for cursor positions and duplicate revision detection.
        """
        history = self._require_history(agent_id)
        with self._scope_locks(workspace), history.owner_lock(agent_id):
            pending = self._pending(history, agent_id)
            if pending is None:
                for scope in self._scopes:
                    if sync_scope is not None and scope != sync_scope:
                        continue
                    path = self._path(workspace, scope)
                    history.sync(agent_id, scope, _read_entries(path), path)
            return self._settled_revisions(history, agent_id, pending)

    def entries_at(
        self, workspace: Path, agent_id: str, revision_id: int | None
    ) -> dict[MemoryScope, list[str]]:
        """Return each scope's entries after *revision_id*, or the current ones for ``None``."""
        revisions = (
            self.history(workspace, agent_id)
            if revision_id is None
            else self.recorded_revisions(agent_id)
        )
        if revision_id is not None:
            _require_revisions(revisions, [revision_id])
        return state_at(revisions, revision_id, self._scopes)

    def compare(
        self, workspace: Path, agent_id: str, from_id: int, to_id: int | None = None
    ) -> dict[MemoryScope, tuple[MemoryChange, ...]]:
        """Describe how each scope changed from *from_id* to *to_id* (current for ``None``)."""
        revisions = (
            self.history(workspace, agent_id)
            if to_id is None
            else self.recorded_revisions(agent_id)
        )
        _require_revisions(revisions, [from_id] if to_id is None else [from_id, to_id])
        before = state_at(revisions, from_id, self._scopes)
        after = state_at(revisions, to_id, self._scopes)
        return {scope: diff_entries(before[scope], after[scope]) for scope in self._scopes}

    def recorded_revisions(self, agent_id: str) -> list[MemoryRevision]:
        """Return the revisions the Agent's Memory history holds, oldest first.

        Unlike :meth:`history`, this reads only the history: outside changes of
        the files not noticed yet are not recorded first. An Agent without a
        history has no revisions.
        """
        if self._history is None:
            return []
        with self._history.owner_lock(agent_id):
            pending = self._pending(self._history, agent_id)
            return self._settled_revisions(self._history, agent_id, pending)

    @staticmethod
    def _pending(history: MemoryHistory, owner_id: str) -> journal.RevertIntent | None:
        path = history.revert_journal(owner_id)
        return journal.read_intent(path) if path is not None else None

    @staticmethod
    def _settled_revisions(
        history: MemoryHistory, owner_id: str, pending: journal.RevertIntent | None
    ) -> list[MemoryRevision]:
        revisions = history.revisions(owner_id)
        if pending is None:
            return revisions
        return [item for item in revisions if item.revert_transaction != pending.transaction]

    def check_revert(
        self,
        workspace: Path,
        revision_ids: Sequence[int],
        *,
        writer: MemoryWriter,
        strict: bool = False,
        related: Collection[int] = (),
    ) -> tuple[MemoryScope, ...]:
        """Check that :meth:`revert` of *revision_ids* would succeed now; change no entry.

        Returns the scopes the revert would change and raises what it would
        raise before writing: :class:`MemoryRevertError`,
        :class:`MemoryBudgetError` or :class:`MemoryError`. Outside changes of
        the files are recorded first, as every history read does. *strict* and
        *related* work as for :meth:`revert`.
        """
        agent_id = self._writer_owner(writer) or ""
        history = self._require_history(agent_id)
        if not revision_ids:
            raise MemoryError("name at least one revision to revert")
        with self._scope_locks(workspace), history.owner_lock(agent_id):
            intent = self._revert_intent(
                history,
                agent_id,
                workspace,
                revision_ids,
                writer=writer,
                strict=strict,
                related=related,
            )
            return tuple(item.scope for item in intent.scopes) if intent is not None else ()

    def revert(
        self,
        workspace: Path,
        revision_ids: Sequence[int],
        *,
        writer: MemoryWriter,
        strict: bool = False,
        related: Collection[int] = (),
    ) -> MemoryRevertResult:
        """Take back the changes of *revision_ids*, resuming the same pending operation.

        Returns the changed scopes and the ``revert`` revisions that recorded them.
        Raises :class:`MemoryRevertError` when later changes built
        on a reverted one and :class:`MemoryBudgetError` when restored entries
        would exceed a budget, both before writing anything. With *strict*, any
        later revision outside *revision_ids* and *related* that added, removed or
        replaced an entry text one of them changed refuses the revert too, even
        when the change could still be taken back. Every changed scope is
        written before any is recorded: when a write fails, the scopes already
        written get their earlier content back and the failure is raised, or
        :class:`MemoryRevertIncompleteError` when that restore fails too; the
        scopes it names are recorded as reverted. A failure during recording
        keeps the intent for an idempotent retry of the same revision set.
        """
        agent_id = self._writer_owner(writer) or ""
        history = self._require_history(agent_id)
        if not revision_ids:
            raise MemoryError("name at least one revision to revert")
        with self._scope_locks(workspace), history.owner_lock(agent_id):
            path = history.revert_journal(agent_id)
            assert path is not None
            intent = self._revert_intent(
                history,
                agent_id,
                workspace,
                revision_ids,
                writer=writer,
                strict=strict,
                related=related,
                publish_to=path,
            )
            if intent is None:
                return MemoryRevertResult(changed=(), revisions=())
            return self._finish_revert(history, agent_id, path, intent, workspace)

    def resume_compensation(
        self,
        workspace: Path,
        *,
        writer: MemoryWriter,
        related: Collection[int],
        check_only: bool = False,
    ) -> bool:
        """Settle a journaled rollback of this Learning Run's earlier undo."""
        owner_id = self._writer_owner(writer)
        history = self._history
        if history is None or not owner_id or writer.run_id is None or not related:
            return False
        with self._scope_locks(workspace), history.owner_lock(owner_id):
            pending = self._pending(history, owner_id)
            if (
                pending is None
                or pending.writer.run_id != writer.run_id
                or (writer.project_id is not None and pending.writer.agent_id != writer.agent_id)
            ):
                return False
            if not set(pending.revision_ids).issubset(related):
                # A duplicate compensation target cannot appear in the caller's
                # uniquely addressable lineage. Check the journal's actual IDs
                # before treating this Run's pending work as unrelated.
                _require_revisions(history.revisions(owner_id), pending.revision_ids)
                return False
            intent = self._require_pending_revert(history, owner_id, workspace, pending)
            if check_only:
                return True
            path = history.revert_journal(owner_id)
            assert path is not None
            self._finish_revert(history, owner_id, path, intent, workspace)
            return True

    def _finish_revert(
        self,
        history: MemoryHistory,
        owner_id: str,
        path: Path,
        intent: journal.RevertIntent,
        workspace: Path,
    ) -> MemoryRevertResult:
        partial: MemoryRevertIncompleteError | None = None
        scopes = intent.recorded_scopes
        try:
            # A prior exclusive publish or phase update may have reached the
            # directory before its flush reported a failure.
            sync_directory(path.parent)
        except OSError as error:
            raise MemoryRevertIncompleteError(scopes or (), error, pending=True) from error
        if scopes is None:
            states = _scope_states(workspace, intent)
            try:
                scopes = _write_scopes(workspace, intent, states)
            except MemoryRevertIncompleteError as error:
                partial = error
                scopes = error.changed
            except Exception:
                # Every file has either stayed unchanged or been restored.
                journal.retire_intent(path)
                raise
            try:
                if any(states.values()):
                    sync_directory(workspace)
                journal.write_intent(path, replace(intent, recorded_scopes=scopes))
            except Exception as error:
                raise MemoryRevertIncompleteError(scopes, error, pending=True) from error
        try:
            recorded = self._record_reverts(history, owner_id, intent, workspace, scopes)
            journal.retire_intent(path)
        except Exception as error:
            raise MemoryRevertIncompleteError(scopes, error, pending=True) from error
        for item in intent.scopes:
            if item.scope in scopes:
                before = _decode_entries(self._path(workspace, item.scope), item.original)
                _log_mutation("reverted", item.scope, before, item.entries, intent.writer)
        if partial is not None:
            writer = intent.writer
            _LOGGER.warning(
                "Memory revert failed part-way (agent=%s project=%s scopes=%s actor=%s)",
                writer.agent_id or "unknown",
                writer.project_id or "none",
                ",".join(partial.changed),
                writer.actor,
            )
            partial.revisions = recorded
            raise partial
        return MemoryRevertResult(changed=scopes, revisions=recorded)

    def _record_reverts(
        self,
        history: MemoryHistory,
        owner_id: str,
        intent: journal.RevertIntent,
        workspace: Path,
        scopes: Sequence[MemoryScope],
    ) -> tuple[MemoryRevision, ...]:
        recorded: list[MemoryRevision] = []
        writer = intent.writer
        for item in intent.scopes:
            scope = item.scope
            if scope not in scopes:
                continue
            before = _decode_entries(self._path(workspace, scope), item.original)
            revision = history.record(
                owner_id,
                scope,
                kind="revert",
                actor=writer.actor,
                changes=diff_entries(before, item.entries),
                before=before,
                entries=item.entries,
                session_id=writer.session_id,
                run_id=writer.run_id,
                run_kind=writer.run_kind,
                agent_id=writer.agent_id if self._project else None,
                reverts=item.revisions,
                revert_transaction=intent.transaction,
            )
            if revision is None:
                raise MemoryError("The Memory undo could not record its revision.")
            recorded.append(revision)
        return tuple(recorded)

    def _revert_intent(
        self,
        history: MemoryHistory,
        agent_id: str,
        workspace: Path,
        revision_ids: Sequence[int],
        *,
        writer: MemoryWriter,
        strict: bool,
        related: Collection[int],
        publish_to: Path | None = None,
    ) -> journal.RevertIntent | None:
        """Load the matching intent or preflight a new revert under the owner locks."""
        pending = self._pending(history, agent_id)
        if pending is not None:
            if set(pending.revision_ids) != set(revision_ids):
                raise MemoryError("A Memory undo is pending. Retry the same revisions first.")
            return self._require_pending_revert(history, agent_id, workspace, pending)

        # Sync can assign the next revision number to an unobserved outside
        # edit. A missing target must never select that edit by accident.
        _require_revisions(history.revisions(agent_id), revision_ids)
        workspace_id = _workspace_identity(workspace)
        paths = {scope: self._path(workspace, scope) for scope in self._scopes}
        originals = {scope: _revert_file(path) for scope, path in paths.items()}
        current: dict[MemoryScope, list[str]] = {}
        for scope, path in paths.items():
            current[scope] = _decode_entries(path, originals[scope][0])
            history.sync(agent_id, scope, current[scope], path)
        revisions = history.revisions(agent_id)
        targets = _require_revisions(revisions, revision_ids)
        links = MemoryRevisionLinks(revisions)
        links.require(targets)
        baselines = [target.id for target in targets if target.kind == "baseline"]
        if baselines:
            raise MemoryError(
                f"revision {baselines[0]} records a Memory baseline, not a change, "
                "and cannot be reverted"
            )
        if strict:
            exempt = {target.position for target in targets}
            if related:
                exempt.update(links.related_positions(related))
            touched = later_touches(targets, revisions, exempt_positions=exempt)
            if touched:
                raise MemoryRevertError(touched)
        targets = links.pending_targets(targets)
        if not targets:
            return None
        reverted, conflicts = revert_revisions(current, targets, links)
        if conflicts:
            raise MemoryRevertError(conflicts)
        changed = [scope for scope in self._scopes if reverted[scope] != current[scope]]
        for scope in changed:
            _enforce_scope_budget(scope, reverted[scope], _total(current[scope]))
            _encode_entries(paths[scope], reverted[scope])
        if not changed:
            return None
        planned = journal.RevertIntent(
            transaction=new_id("memrev"),
            workspace=workspace_id,
            history_head=revisions[-1].id,
            history_length=len(revisions),
            revision_ids=tuple(dict.fromkeys(revision_ids)),
            writer=writer,
            scopes=tuple(
                journal.RevertScope(
                    scope,
                    *originals[scope],
                    tuple(reverted[scope]),
                    tuple(item.id for item in targets if item.scope == scope),
                )
                for scope in changed
            ),
        )
        if publish_to is not None:
            journal.write_intent(publish_to, planned, new=True)
        return planned

    def _require_pending_revert(
        self, history: MemoryHistory, owner_id: str, workspace: Path, pending: journal.RevertIntent
    ) -> journal.RevertIntent:
        pending_scopes = tuple(item.scope for item in pending.scopes)
        if tuple(scope for scope in self._scopes if scope in pending_scopes) != pending_scopes:
            raise MemoryError("The pending Memory undo belongs to another scope.")
        revisions = history.revisions(owner_id)
        targets = _require_revisions(revisions, pending.revision_ids)
        MemoryRevisionLinks(revisions).require(targets)
        length = pending.history_length
        if length is None:
            (head,) = _require_revisions(revisions, [pending.history_head])
            length = head.position + 1
        if (
            not 0 < length <= len(revisions)
            or revisions[length - 1].id != pending.history_head
            or any(item.revert_transaction != pending.transaction for item in revisions[length:])
        ):
            raise MemoryError("Memory history changed while an undo was pending.")
        if pending.recorded_scopes is None:
            _scope_states(workspace, pending)
        return pending

    def scope_usage(self, workspace: Path, scope: MemoryScope) -> tuple[int, int]:
        """Return a scope's used characters and its budget."""
        validated_scope = validate_memory_scope(scope)
        entries = _read_entries(self._path(workspace, validated_scope))
        return _scope_usage(validated_scope, entries)

    def render_scopes(self, workspace: Path, scopes: Sequence[MemoryScope]) -> str:
        return self.render_scopes_with_count(workspace, scopes)[0]

    def render_scopes_with_count(
        self, workspace: Path, scopes: Sequence[MemoryScope]
    ) -> tuple[str, int]:
        """Render scopes exactly as the memory block shows them: heading, usage, bullets."""
        blocks = []
        count = 0
        for scope in scopes:
            validated_scope = validate_memory_scope(scope)
            entries = _read_entries(self._path(workspace, validated_scope))
            blocks.append(_format_scope(validated_scope, _total(entries), entries))
            count += len(entries)
        return "\n\n".join(blocks), count

    def read_prompt_files(
        self,
        workspace: Path,
        mode: MemoryPromptMode,
        *,
        memory_tool: str | None,
        on_read: Callable[[FileRead], None] | None = None,
    ) -> str:
        """Return the rendered pinned-memory entries for a mode.

        The data half of the memory block — only the per-scope entry lists, with no
        ``<memory>`` wrapper and no guidance (those live in the ``memory:guidance``
        block itself). Each selected scope renders under its heading label (see
        :data:`MEMORY_SCOPE_LABELS`) followed by its ``- `` bullet entries, or the
        empty-scope placeholder when it has none. The ``memory_files`` producer calls
        this so the file reading stays in the memory domain. ``off`` mode reads nothing
        (``""``); a not-yet-created or emptied file renders as its label plus the
        placeholder. An unreadable file is omitted from the prompt.

        A scope above its budget (a hand edit) shows the entries that fit, in file
        order, and a notice counting the rest. *memory_tool* is the name under which
        the Agent can call the memory Tool, or ``None`` when it cannot; the notice
        names the Tool only when it is given.
        """
        validated_mode = validate_memory_prompt_mode(mode)
        return self.read_prompt_scopes(
            workspace,
            MEMORY_PROMPT_MODE_SCOPES[validated_mode],
            memory_tool=memory_tool,
            on_read=on_read,
        )

    def read_prompt_scopes(
        self,
        workspace: Path,
        scopes: Sequence[MemoryScope],
        *,
        memory_tool: str | None,
        on_read: Callable[[FileRead], None] | None = None,
        strict: bool = False,
    ) -> str:
        """Render selected scopes, failing an explicit load if a file is unreadable."""
        blocks = (
            self._render_prompt_scope(
                Path(workspace), validate_memory_scope(scope), memory_tool, on_read, strict=strict
            )
            for scope in scopes
        )
        return "\n\n".join(block for block in blocks if block)

    def _render_prompt_scope(
        self,
        workspace: Path,
        scope: MemoryScope,
        memory_tool: str | None,
        on_read: Callable[[FileRead], None] | None,
        *,
        strict: bool,
    ) -> str:
        """Render one scope for the System Prompt, cut to the scope's budget."""
        path = self._path(workspace, scope)
        reads: list[FileRead] = []
        try:
            entries = _decode_entries(path, _read_file(path, on_read=reads.append))
        except (MemoryError, OSError) as error:
            if strict:
                raise MemoryError(str(error)) from error
            if _UNREADABLE_PROMPT_FILES.started(path):
                _LOGGER.warning(
                    "Omitted unreadable Memory from the prompt (path=%s error=%s)",
                    path,
                    type(error.__cause__ or error).__name__,
                )
            return ""
        if _UNREADABLE_PROMPT_FILES.ended(path):
            _LOGGER.info("Restored Memory in the prompt (path=%s)", path)
        used = _total(entries)
        budget = _MAX_SCOPE_BUDGET[scope]
        shown, omitted = _fit_budget(entries, budget)
        condition = str(path)
        if not omitted:
            if on_read is not None:
                for read in reads:
                    on_read(read)
            if _PROMPT_CUT_CONDITIONS.ended(condition):
                _LOGGER.info("Showed all Memory entries in the prompt again (path=%s)", path)
            return _format_scope(scope, used, entries)
        if _PROMPT_CUT_CONDITIONS.started(condition):
            _LOGGER.warning(
                "Left Memory entries above the budget out of the prompt "
                "(path=%s chars=%d budget=%d omitted=%d)",
                path,
                used,
                budget,
                len(omitted),
            )
        list_hint = (
            _PROMPT_CUT_LIST_HINT.format(memory_tool=memory_tool, scope=scope)
            if memory_tool is not None
            else ""
        )
        notice = _PROMPT_CUT_NOTICE.format(
            count=len(omitted),
            noun="entry" if len(omitted) == 1 else "entries",
            chars=_total(omitted),
            budget=budget,
            list_hint=list_hint,
        )
        return f"{_format_scope(scope, used, shown, placeholder=False)}\n{notice}"

    def _path(self, workspace: Path, scope: MemoryScope) -> Path:
        return memory_file(workspace, scope)

    @contextmanager
    def _mutation_lock(self, path: Path, writer: MemoryWriter) -> Iterator[None]:
        owner_id = self._writer_owner(writer)
        lock = (
            self._history.owner_lock(owner_id)
            if self._history is not None and owner_id
            else nullcontext()
        )
        with self._file_lock(path), lock:
            yield

    @contextmanager
    def _scope_locks(self, workspace: Path) -> Iterator[None]:
        # Always in the owner's scope order; single-scope mutations hold one lock.
        with ExitStack() as stack:
            for scope in self._scopes:
                stack.enter_context(self._file_lock(self._path(workspace, scope)))
            yield

    def _require_history(self, agent_id: str) -> MemoryHistory:
        if self._history is None or not self._history.available(agent_id):
            owner = "Project" if self._project else "Agent"
            raise MemoryError(f"{owner} '{agent_id}' has no Memory history")
        return self._history

    def _read_synced(
        self,
        path: Path,
        scope: MemoryScope,
        writer: MemoryWriter,
        expected_scope_version: str | None = None,
    ) -> list[str]:
        owner_id = self._writer_owner(writer)
        if self._history is not None and owner_id:
            pending = self._history.revert_journal(owner_id)
            if pending is not None and journal.pending(pending):
                raise MemoryError(journal.MUTATION_PENDING)
        if expected_scope_version is None:
            entries = _read_entries(path)
        else:
            entries, version = self._entry_snapshot(path, scope, owner_id)
            current_file, _, current_head = version.partition(":")
            observed_file, _, observed_head = expected_scope_version.partition(":")
            if current_file != observed_file or (
                "?" not in (observed_head, current_head) and observed_head != current_head
            ):
                raise MemoryError(
                    "Memory entries have changed. Reload the list and select the entry again."
                )
        if self._history is not None and owner_id:
            try:
                self._history.sync(owner_id, scope, entries, path)
            except Exception as exc:  # the change goes ahead without its history
                _log_history_failure("not updated before a change", exc)
        return entries

    def _commit(
        self,
        path: Path,
        scope: MemoryScope,
        event: str,
        before: list[str],
        after: list[str],
        writer: MemoryWriter,
        *,
        removed_index: int | None = None,
    ) -> int | None:
        """Write *after*, log it and record it; return the recorded revision's id."""
        _write_memory_file(path, _encode_entries(path, after))
        _log_mutation(event, scope, before, after, writer)
        owner_id = self._writer_owner(writer)
        if self._history is None or not owner_id:
            return None
        try:
            # Equal neighbors make the removed position unknowable from text alone.
            changes = (
                (MemoryChange("removed", before[removed_index], removed_index),)
                if removed_index is not None
                else diff_entries(before, after)
            )
            revision = self._history.record(
                owner_id,
                scope,
                kind="edit",
                actor=writer.actor,
                changes=changes,
                before=before,
                entries=after,
                session_id=writer.session_id,
                run_id=writer.run_id,
                run_kind=writer.run_kind,
                agent_id=writer.agent_id if self._project else None,
            )
            return revision.id if revision is not None else None
        except Exception as exc:  # never fail the change the history describes
            _log_history_failure("did not record a change", exc)
            return None


def _normalize_entry_content(content: object) -> str:
    if not isinstance(content, str):
        raise MemoryInputError("Nothing was changed. Supply the entry as text in content.")
    normalized = _WHITESPACE_PATTERN.sub(" ", content).strip()
    if not normalized:
        raise MemoryInputError("Nothing was changed. Supply the entry's text in content.")
    if len(normalized) > _MAX_ENTRY_LENGTH:
        raise MemoryInputError(
            f"Nothing was changed. The entry contains {len(normalized)} characters. "
            f"Shorten it to {_MAX_ENTRY_LENGTH} characters or fewer."
        )
    try:
        normalized.encode("utf-8")
    except UnicodeEncodeError as error:
        raise MemoryInputError(
            "Nothing was changed. Replace the invalid Unicode character in content and retry."
        ) from error
    return normalized


def _log_mutation(
    event: str,
    scope: MemoryScope,
    before: Sequence[str],
    after: Sequence[str],
    writer: MemoryWriter,
) -> None:
    """Log one changed Memory file: counts and sizes only, never entry text."""
    if list(before) == list(after):
        return
    _LOGGER.info(
        "Memory entry %s (agent=%s project=%s scope=%s actor=%s entries=%d chars_delta=%+d)",
        event,
        writer.agent_id or "unknown",
        writer.project_id or "none",
        scope,
        writer.actor,
        len(after),
        _total(after) - _total(before),
    )


def _log_history_failure(event: str, error: Exception) -> None:
    """Log a history failure that a Memory change went ahead without."""
    if isinstance(error, MemoryError):
        _LOGGER.warning("Memory history %s: %s", event, error)
    else:
        _LOGGER.error("Memory history %s", event, exc_info=error)


def _total(entries: Sequence[str]) -> int:
    return sum(len(entry) for entry in entries)


def _fit_budget(entries: Sequence[str], budget: int) -> tuple[list[str], list[str]]:
    """Split *entries* into those that fit *budget* in file order and the rest.

    An entry that does not fit is skipped and later, shorter ones still fit, so one
    oversized entry cannot hide the others.
    """
    shown: list[str] = []
    omitted: list[str] = []
    used = 0
    for entry in entries:
        if used + len(entry) <= budget:
            shown.append(entry)
            used += len(entry)
        else:
            omitted.append(entry)
    return shown, omitted


def _format_scope(
    scope: MemoryScope, used: int, entries: Sequence[str], *, placeholder: bool = True
) -> str:
    """Return a scope's label with its usage, then *entries* as ``- `` bullets.

    With no entries, *placeholder* adds the empty-scope text below the label.
    """
    # Chat's quoting imports prompt state, which itself imports Memory.
    from core.chat.wire_shaping import quote_external_value

    label = f"{MEMORY_SCOPE_LABELS[scope]} ({used}/{_MAX_SCOPE_BUDGET[scope]} chars used)"
    if not entries:
        return f"{label}\n{_EMPTY_SCOPE_TEXT}" if placeholder else label
    body = "\n".join(f"{_BULLET_PREFIX}{quote_external_value(entry)}" for entry in entries)
    return f"{label}\n{body}"


def _require_revisions(
    revisions: Sequence[MemoryRevision], revision_ids: Sequence[int]
) -> list[MemoryRevision]:
    wanted = set(revision_ids)
    by_id: dict[int, MemoryRevision] = {}
    for revision in revisions:
        if revision.id in wanted:
            if revision.id in by_id:
                raise MemoryError(
                    f"Memory history contains multiple revisions numbered {revision.id}. "
                    "This operation needs a unique revision."
                )
            by_id[revision.id] = revision
    missing = [revision_id for revision_id in revision_ids if revision_id not in by_id]
    if missing:
        last = max((revision.id for revision in revisions), default=0)
        known = f"revisions run from 1 to {last}" if last else "the history is empty"
        raise MemoryError(f"revision {missing[0]} does not exist; {known}")
    return [by_id[revision_id] for revision_id in dict.fromkeys(revision_ids)]


def _enforce_scope_budget(scope: MemoryScope, entries: list[str], previous_total: int) -> None:
    """Reject a mutation that pushes a scope's tool-managed entries past its budget.

    A non-increasing change (shrink or remove) is always allowed so the model can
    always dig out of an over-budget state — e.g. after the budget is lowered or
    pre-existing entries already exceed it.
    """
    budget = _MAX_SCOPE_BUDGET[scope]
    total = sum(len(entry) for entry in entries)
    if total > budget and total > previous_total:
        raise MemoryBudgetError(scope, total, budget)


def _scope_usage(scope: MemoryScope, entries: Sequence[str]) -> tuple[int, int]:
    return _total(entries), _MAX_SCOPE_BUDGET[scope]


def _entry_index(entry_id: int, entries: list[str]) -> int:
    if not isinstance(entry_id, int) or isinstance(entry_id, bool):
        raise MemoryError("entry_id must be an integer")
    if entry_id < 1 or entry_id > len(entries):
        raise MemoryError(f"entry_id must be between 1 and {len(entries)}")
    return entry_id - 1


def match_memory_entries(entries: Sequence[str], old_text: str) -> list[int]:
    """Find stored or rendered entry text, preserving literal whole-entry priority."""
    shown = old_text.lstrip()
    bullet = len(shown) > 1 and shown[0] == "-" and shown[1].isspace()
    locator = (shown[2:] if bullet else shown).strip()
    if not locator:
        raise MemoryInputError("Nothing was changed. Supply part of an entry's text in old_text.")
    if len(locator) >= 2 and (locator[0], locator[-1]) in {('"', '"'), ("“", "”")}:
        from core.chat.wire_shaping import quote_external_value

        rendered = [quote_external_value(entry) for entry in entries]
        copied = _locator_matches(rendered, locator, whole_entry=True)
        if bullet:
            # Dropping the renderer's delimiters could redirect - "Rivet" to
            # the distinct entry that stores the quotation marks themselves.
            return copied
        if locator in entries:
            # Without a bullet the exact literal, including its quotes, is addressable.
            return [entries.index(locator)]
    else:
        fragment = _copied_fragment(locator)
        copied = _locator_matches(entries, fragment) if fragment else []
        if bullet:
            # An unquoted dash can be part of the stored fact itself.
            copied.extend(_locator_matches(entries, shown.strip()))
    # Literal text can itself describe an escape. A fragment with distinct
    # readings cannot choose between them, even if one is a whole entry.
    return sorted(set(copied).union(_locator_matches(entries, locator)))


def _copied_fragment(locator: str) -> str | None:
    """Decode only escapes Memory's renderer actually puts in a copy."""
    if "\\" not in locator:
        return None
    try:
        decoded = json.loads(f'"{locator}"')
    except ValueError:
        return None
    from core.chat.wire_shaping import quote_external_value

    return decoded if quote_external_value(decoded)[1:-1] == locator else None


def _locator_matches(entries: Sequence[str], locator: str, whole_entry: bool = False) -> list[int]:
    if locator in entries:
        return [entries.index(locator)]
    if not whole_entry:
        partial = [index for index, entry in enumerate(entries) if locator in entry]
        if partial:
            return partial
    whole: set[int] = set()
    partial_matches: set[int] = set()
    # A copied em dash can be one or two hyphens. Never equate a stored single
    # hyphen with a stored double hyphen by folding those spellings themselves.
    dash_forms = ("-", "--") if "—" in locator or any("—" in e for e in entries) else ("-",)
    for dash in dash_forms:
        needle = _loose_entry_key(locator, dash)
        if not needle:
            continue
        for index, entry in enumerate(entries):
            value = _loose_entry_key(entry, dash)
            if value == needle:
                whole.add(index)
            elif not whole_entry and needle in value:
                partial_matches.add(index)
    if whole:
        return [min(whole)] if len({entries[i] for i in whole}) == 1 else sorted(whole)
    return sorted(partial_matches)


def _loose_entry_key(text: str, dash: str) -> str:
    from core.tools.fuzzy_match import fold_for_search

    folded = unicodedata.normalize("NFKC", text.replace("—", dash)).casefold()
    return fold_for_search(folded).text.strip()


def _single_match(scope: MemoryScope, entries: list[str], old_text: str) -> int:
    matches = match_memory_entries(entries, old_text)
    if len(matches) != 1:
        raise MemoryMatchError(
            scope,
            old_text,
            matches=[entries[index] for index in matches],
            entries=entries,
        )
    return matches[0]


def _memory_entries(scope: MemoryScope, entries: list[str]) -> list[MemoryEntry]:
    return [
        MemoryEntry(id=index, scope=scope, content=entry) for index, entry in enumerate(entries, 1)
    ]
