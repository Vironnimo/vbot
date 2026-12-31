"""Workspace Memory file persistence, matching, history and bounded rendering."""

from __future__ import annotations

import hashlib
import os
import threading
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar
from weakref import WeakValueDictionary

from core.memory import _revert_journal as journal
from core.memory._definitions import (
    _INTERNAL_WRITER,
    _LOGGER,
    MEMORY_PROMPT_MODE_SCOPES,
    PERSONAL_MEMORY_SCOPES,
    MemoryEntry,
    MemoryError,
    MemoryImportResult,
    MemoryPromptMode,
    MemoryRevertResult,
    MemoryScope,
    MemoryTextChange,
    MemoryWriter,
    memory_file,
    validate_memory_prompt_mode,
    validate_memory_scope,
)
from core.memory._entries import (
    _enforce_scope_budget,
    _entry_index,
    _log_mutation,
    _memory_entries,
    _normalize_entry_content,
    _scope_usage,
    _total,
)
from core.memory._files import (
    _decode_entries,
    _encode_entries,
    _identity,
    _read_entries,
    _read_file,
    _write_memory_file,
)
from core.memory._history import (
    MemoryChange,
    MemoryHistory,
    MemoryRevision,
    diff_entries,
    state_at,
)
from core.memory._matching import _single_match, match_memory_entries
from core.memory._rendering import _format_scope, _render_prompt_scope
from core.memory._revert import MemoryRevert, _pending, _require_revisions
from core.tools.file_state import FileRead
from core.utils.ids import is_safe_id

if TYPE_CHECKING:
    from core.external_history import ExternalMemory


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
    _file_locks: ClassVar[WeakValueDictionary[str, threading.Lock]] = WeakValueDictionary()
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
        entries = _read_entries(memory_file(workspace, validated_scope))
        return _memory_entries(validated_scope, entries)

    def list_entries_with_version(
        self, workspace: Path, scope: MemoryScope, owner_id: str
    ) -> tuple[list[MemoryEntry], str]:
        path = memory_file(workspace, scope)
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
        path = memory_file(workspace, validated_scope)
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
        path = memory_file(workspace, validated_scope)
        normalized = list(dict.fromkeys(_normalize_entry_content(value) for value in contents))
        if source_document is not None and not is_safe_id(source_document.source):
            raise MemoryError("Invalid Memory source name")
        with self._mutation_lock(path, writer):
            before = self._read_synced(path, validated_scope, writer)
            positions: dict[str, int] = {}
            for position, value in enumerate(before, 1):
                positions.setdefault(value, position)
            after = list(before)
            for value in normalized:
                if value not in positions:
                    after.append(value)
                    positions[value] = len(after)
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
                MemoryEntry(
                    positions[value],
                    validated_scope,
                    value,
                    revision if positions[value] > len(before) else None,
                    unchanged=positions[value] <= len(before),
                )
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
        path = memory_file(workspace, validated_scope)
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
        path = memory_file(workspace, validated_scope)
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
        entries = _read_entries(memory_file(workspace, validated_scope))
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
        path = memory_file(workspace, validated_scope)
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
        path = memory_file(workspace, validated_scope)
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
            pending = _pending(history, agent_id)
            if pending is None:
                for scope in self._scopes:
                    if sync_scope is not None and scope != sync_scope:
                        continue
                    path = memory_file(workspace, scope)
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
            pending = _pending(self._history, agent_id)
            return self._settled_revisions(self._history, agent_id, pending)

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
            undo = MemoryRevert(history, agent_id, workspace, self._scopes)
            intent = undo.prepare(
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
            undo = MemoryRevert(history, agent_id, workspace, self._scopes)
            intent = undo.prepare(
                revision_ids,
                writer=writer,
                strict=strict,
                related=related,
                publish_to=path,
            )
            if intent is None:
                return MemoryRevertResult(changed=(), revisions=())
            return undo.finish(path, intent)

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
            pending = _pending(history, owner_id)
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
            undo = MemoryRevert(history, owner_id, workspace, self._scopes)
            intent = undo.require_pending(pending)
            if check_only:
                return True
            path = history.revert_journal(owner_id)
            assert path is not None
            undo.finish(path, intent)
            return True

    def scope_usage(self, workspace: Path, scope: MemoryScope) -> tuple[int, int]:
        """Return a scope's used characters and its budget."""
        validated_scope = validate_memory_scope(scope)
        entries = _read_entries(memory_file(workspace, validated_scope))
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
            entries = _read_entries(memory_file(workspace, validated_scope))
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
            _render_prompt_scope(
                Path(workspace), validate_memory_scope(scope), memory_tool, on_read, strict=strict
            )
            for scope in scopes
        )
        return "\n\n".join(block for block in blocks if block)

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
                stack.enter_context(self._file_lock(memory_file(workspace, scope)))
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


def _log_history_failure(event: str, error: Exception) -> None:
    """Log a history failure that a Memory change went ahead without."""
    if isinstance(error, MemoryError):
        _LOGGER.warning("Memory history %s: %s", event, error)
    else:
        _LOGGER.error("Memory history %s", event, exc_info=error)
