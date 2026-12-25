"""Append-only change history of an Identity Agent's pinned Memory.

Each Agent has one JSON Lines file, ``<agents_root>/<agent_id>/memory-history.jsonl``,
outside its Workspace: file Tools do not see it, and it moves and archives with
the Agent. Every line is one revision of one scope with a sequential id. A
revision records its changed entries, not the whole file; replaying them gives
any earlier state. Two kinds carry the complete state instead: ``baseline``, the
entries when a scope's history starts or resumes, and ``external``, a change made to
the file outside the Memory service (a file Tool, a shell, an editor), which is
noticed on the next Memory operation and dated by the file's modification time.

A line that is not a readable revision (a torn write, a hand edit) is skipped;
an append after a last line without its newline starts a new line, so the
fragment stays separate and the new revision stays readable.

Callers hold the scope file's lock; the history file has its own lock, always
taken last.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import threading
from bisect import bisect_right
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from core.memory._revision_links import MemoryRevisionLinks
from core.utils.file_status import is_dir_strict
from core.utils.logging import get_logger
from core.utils.timestamps import format_canonical_timestamp, utc_now_timestamp

if TYPE_CHECKING:
    from core.memory.memory import MemoryScope

_LOGGER = get_logger("memory.history")

HISTORY_FILE_NAME = "memory-history.jsonl"
_REVERT_FILE_NAME = "memory-revert.json"
_FORMAT_VERSION = 1

MemoryChangeOp = Literal["added", "removed", "replaced"]
MemoryRevisionKind = Literal["baseline", "edit", "external", "revert"]
_CHANGE_OPS = frozenset({"added", "removed", "replaced"})
_REVISION_KINDS = frozenset({"baseline", "edit", "external", "revert"})
_SCOPES = frozenset({"agent", "user", "project"})


@dataclass(frozen=True)
class MemoryChange:
    """One changed entry: ``text`` is the added, removed or new text.

    ``previous`` is a replaced entry's old text. ``index`` is the entry's
    position: before the change for removed and replaced entries, after it for
    added ones.
    """

    op: MemoryChangeOp
    text: str
    index: int
    previous: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"op": self.op, "text": self.text, "index": self.index}
        if self.previous is not None:
            data["previous"] = self.previous
        return data


@dataclass(frozen=True)
class MemoryRevision:
    """One recorded change of one Memory scope.

    ``actor`` names who changed it (``tool``, ``rpc``, ``internal``, or
    ``external`` for a change outside the service); ``session_id``/``run_id``
    name the Run of a Tool change and ``run_kind`` its Run kind (such as
    ``user`` or ``memory_reflection``). ``entries`` holds the complete state of a
    ``baseline`` or ``external`` revision; ``reverts`` the revisions a
    ``revert`` took back.
    """

    id: int
    at: str
    scope: MemoryScope
    kind: MemoryRevisionKind
    actor: str
    state: str
    changes: tuple[MemoryChange, ...] = ()
    entries: tuple[str, ...] | None = None
    session_id: str | None = None
    run_id: str | None = None
    run_kind: str | None = None
    reverts: tuple[int, ...] = ()
    agent_id: str | None = None
    revert_transaction: str | None = None
    # Stable only within this in-memory replay of the owner's readable rows.
    position: int = field(default=0, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.id,
            "at": self.at,
            "scope": self.scope,
            "kind": self.kind,
            "actor": self.actor,
            "changes": [change.to_dict() for change in self.changes],
        }
        if self.entries is not None:
            data["entries"] = list(self.entries)
        if self.session_id is not None:
            data["session_id"] = self.session_id
        if self.run_id is not None:
            data["run_id"] = self.run_id
        if self.run_kind is not None:
            data["run_kind"] = self.run_kind
        if self.reverts:
            data["reverts"] = list(self.reverts)
        if self.agent_id is not None:
            data["agent_id"] = self.agent_id
        return data


@dataclass
class _Log:
    """One history file as read: its revisions and each scope's current state."""

    signature: tuple[int, int, int, int] | None
    revisions: list[MemoryRevision] = field(default_factory=list)
    highest_id: int = 0
    states: dict[str, list[str]] = field(default_factory=dict)
    hashes: dict[str, str] = field(default_factory=dict)
    unverified: set[str] = field(default_factory=set)


class MemoryHistory:
    """The Memory histories of the Agents under one agents root."""

    _locks: ClassVar[dict[str, threading.RLock]] = {}
    _locks_guard: ClassVar[threading.Lock] = threading.Lock()
    _logs: ClassVar[dict[str, _Log]] = {}

    def __init__(self, agents_root: Path) -> None:
        self._agents_root = Path(agents_root)

    def available(self, agent_id: str | None) -> bool:
        """Whether *agent_id* names an Agent directory that can hold a history."""
        return self._path(agent_id) is not None

    def sync(self, agent_id: str, scope: MemoryScope, entries: Sequence[str], file: Path) -> None:
        """Record the scope's current entries when the history does not know them yet.

        A ``baseline`` starts a scope's history or confirms an unchanged state
        after a gap. A difference from the replay becomes an ``external`` revision.
        """
        path = self._path(agent_id)
        if path is None:
            return
        with self._lock(path):
            log = self._load(path)
            current = list(entries)
            known = log.states.get(scope)
            if known is None or log.hashes[scope] == _state_hash(current):
                # A gap can hide even a scope's first edit. Confirm an unchanged
                # or empty file once, without claiming it was edited externally.
                if (known is None and current) or scope in log.unverified:
                    self._append(
                        path,
                        log,
                        scope=scope,
                        kind="baseline",
                        actor="external",
                        at=utc_now_timestamp() if scope in log.unverified else _modified_at(file),
                        entries=current,
                        changes=diff_entries(known or [], current),
                    )
                return
            self._append(
                path,
                log,
                scope=scope,
                kind="external",
                actor="external",
                at=_modified_at(file),
                entries=current,
                changes=diff_entries(known, current),
            )

    def record(
        self,
        owner_id: str,
        scope: MemoryScope,
        *,
        kind: MemoryRevisionKind,
        actor: str,
        changes: Sequence[MemoryChange],
        before: Sequence[str],
        entries: Sequence[str],
        session_id: str | None = None,
        run_id: str | None = None,
        run_kind: str | None = None,
        agent_id: str | None = None,
        reverts: Sequence[int] = (),
        revert_transaction: str | None = None,
    ) -> MemoryRevision | None:
        """Append one revision whose ``changes`` led to ``entries``."""
        path = self._path(owner_id)
        if path is None or not changes:
            return None
        with self._lock(path):
            log = self._load(path)
            if revert_transaction is not None:
                for revision in reversed(log.revisions):
                    if (
                        revision.scope == scope
                        and revision.revert_transaction == revert_transaction
                    ):
                        if (
                            revision.kind != kind
                            or revision.actor != actor
                            or revision.changes != tuple(changes)
                            or revision.reverts != tuple(reverts)
                            or revision.state != _state_hash(entries)
                        ):
                            from core.memory.memory import MemoryError

                            raise MemoryError(
                                "The recorded Memory undo does not match its journal."
                            )
                        # An earlier append may have reached disk before its flush failed.
                        # Confirm durability before returning it and retiring its journal.
                        self._sync_existing(path)
                        return revision
            # A failed observation before an ordinary edit can leave the log
            # behind the file. A delta against that missing state cannot replay.
            if log.states.get(scope, []) != list(before):
                return None
            return self._append(
                path,
                log,
                scope=scope,
                kind=kind,
                actor=actor,
                at=utc_now_timestamp(),
                changes=list(changes),
                state=list(entries),
                session_id=session_id,
                run_id=run_id,
                run_kind=run_kind,
                agent_id=agent_id,
                reverts=list(reverts),
                revert_transaction=revert_transaction,
            )

    def revisions(self, agent_id: str) -> list[MemoryRevision]:
        """Return every revision of the Agent's Memory, oldest first."""
        path = self._path(agent_id)
        if path is None:
            return []
        with self._lock(path):
            return list(self._load(path).revisions)

    def revert_journal(self, owner_id: str | None) -> Path | None:
        """Return the intent beside the owner's history even if it cannot be stat'ed."""
        path = self._owner_dir(owner_id)
        return path / _REVERT_FILE_NAME if path is not None else None

    def latest_scope_mutation(self, owner_id: str | None, scope: MemoryScope) -> int:
        path = self._path(owner_id)
        if path is None:
            return 0
        with self._lock(path):
            revisions = self._load(path).revisions
            return next(
                (
                    r.id
                    for r in reversed(revisions)
                    if r.scope == scope and r.kind not in {"baseline", "external"}
                ),
                0,
            )

    @contextmanager
    def owner_lock(self, owner_id: str) -> Iterator[None]:
        """Serialize intent visibility and history mutations for an owner."""
        path = self._owner_dir(owner_id)
        with self._lock(path / HISTORY_FILE_NAME) if path is not None else nullcontext():
            yield

    def _owner_dir(self, agent_id: str | None) -> Path | None:
        if (
            not isinstance(agent_id, str)
            or not agent_id
            or agent_id in {".", ".."}
            or any(separator in agent_id for separator in ("/", "\\", ":", "\0"))
        ):
            return None
        return self._agents_root / agent_id

    def _path(self, agent_id: str | None) -> Path | None:
        agent_dir = self._owner_dir(agent_id)
        if agent_dir is None:
            return None
        try:
            return agent_dir / HISTORY_FILE_NAME if is_dir_strict(agent_dir) else None
        except OSError as exc:
            from core.memory.memory import MemoryError

            raise MemoryError(f"failed to check Memory history in {agent_dir}: {exc}") from exc

    @classmethod
    def _lock(cls, path: Path) -> threading.RLock:
        key = os.path.normcase(os.path.abspath(path))
        with cls._locks_guard:
            return cls._locks.setdefault(key, threading.RLock())

    @staticmethod
    def _sync_existing(path: Path) -> None:
        try:
            with path.open("r+b") as handle:
                os.fsync(handle.fileno())
        except OSError as error:
            from core.memory.memory import MemoryError

            raise MemoryError(f"failed to sync Memory history {path}: {error}") from error

    @classmethod
    def _load(cls, path: Path) -> _Log:
        key = os.path.normcase(os.path.abspath(path))
        signature = _signature(path)
        cached = cls._logs.get(key)
        if cached is not None and cached.signature == signature:
            return cached
        log = _Log(signature=signature)
        if signature is not None:
            try:
                content = path.read_bytes()
            except OSError as exc:
                from core.memory.memory import MemoryError

                raise MemoryError(f"failed to read Memory history {path}: {exc}") from exc
            skipped = 0
            for line in content.split(b"\n"):
                if not line.strip():
                    continue
                revision = _parse_revision(line, len(log.revisions))
                if revision is None:
                    skipped += 1
                    continue
                log.revisions.append(revision)
            _replay(log)
            if skipped:
                _LOGGER.warning("Skipped %d unreadable Memory history lines in %s", skipped, path)
        cls._logs[key] = log
        return log

    @classmethod
    def _append(
        cls,
        path: Path,
        log: _Log,
        *,
        scope: MemoryScope,
        kind: MemoryRevisionKind,
        actor: str,
        at: str,
        entries: Sequence[str] | None = None,
        changes: Sequence[MemoryChange] = (),
        state: Sequence[str] | None = None,
        session_id: str | None = None,
        run_id: str | None = None,
        run_kind: str | None = None,
        agent_id: str | None = None,
        reverts: Sequence[int] = (),
        revert_transaction: str | None = None,
    ) -> MemoryRevision:
        after = list(entries if entries is not None else state or ())
        revision = MemoryRevision(
            id=log.highest_id + 1,
            position=len(log.revisions),
            at=at,
            scope=scope,
            kind=kind,
            actor=actor,
            state=_state_hash(after),
            changes=tuple(changes),
            entries=tuple(entries) if entries is not None else None,
            session_id=session_id,
            run_id=run_id,
            run_kind=run_kind,
            reverts=tuple(reverts),
            agent_id=agent_id,
            revert_transaction=revert_transaction,
        )
        payload = {"v": _FORMAT_VERSION, **revision.to_dict(), "state": revision.state}
        if revert_transaction is not None:
            payload["revert_transaction"] = revert_transaction
        line = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        data = (line + "\n").encode("utf-8")
        try:
            with path.open("a+b") as handle:
                end = handle.seek(0, os.SEEK_END)
                if end:
                    handle.seek(end - 1)
                    if handle.read(1) != b"\n":
                        # A torn last line stays its own (skipped) line instead of
                        # swallowing this revision.
                        data = b"\n" + data
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as exc:
            from core.memory.memory import MemoryError

            raise MemoryError(f"failed to write Memory history {path}: {exc}") from exc
        log.revisions.append(revision)
        log.highest_id = revision.id
        log.states[scope] = after
        log.hashes[scope] = revision.state
        log.unverified.discard(scope)
        log.signature = _signature(path)
        return revision


def state_at(
    revisions: list[MemoryRevision], revision_id: int | None, scopes: Sequence[MemoryScope]
) -> dict[MemoryScope, list[str]]:
    """Replay to a verified historical state, or the file-synced state for ``None``."""
    log = _Log(signature=None, revisions=revisions)
    _replay(log, revision_id)
    unverified = [scope for scope in scopes if scope in log.unverified]
    if revision_id is not None and unverified:
        from core.memory.memory import MemoryError

        raise MemoryError(
            f"Memory history is incomplete at revision {revision_id}: "
            f"cannot verify {' and '.join(unverified)} Memory."
        )
    return {scope: log.states.get(scope, []) for scope in scopes}


def diff_entries(before: Sequence[str], after: Sequence[str]) -> tuple[MemoryChange, ...]:
    """Describe how the entry list *before* became *after*, entry by entry."""
    return _diff_values(before, after, lambda entry: entry)


def _diff_values[T](
    before: Sequence[T], after: Sequence[T], text: Callable[[T], str]
) -> tuple[MemoryChange, ...]:
    # Keep unchanged edge occurrences attached before matching the middle.
    # Otherwise a repeated value can make SequenceMatcher prefer a shifted
    # longer block, describing a simple insertion as moving existing entries.
    prefix = 0
    while prefix < min(len(before), len(after)) and before[prefix] == after[prefix]:
        prefix += 1
    before_end, after_end = len(before), len(after)
    while (
        before_end > prefix
        and after_end > prefix
        and before[before_end - 1] == after[after_end - 1]
    ):
        before_end -= 1
        after_end -= 1
    changes: list[MemoryChange] = []
    matcher = difflib.SequenceMatcher(
        a=list(before[prefix:before_end]), b=list(after[prefix:after_end]), autojunk=False
    )
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        i1, i2, j1, j2 = i1 + prefix, i2 + prefix, j1 + prefix, j2 + prefix
        paired = min(i2 - i1, j2 - j1) if tag == "replace" else 0
        for offset in range(paired):
            changes.append(
                MemoryChange(
                    "replaced",
                    text(after[j1 + offset]),
                    i1 + offset,
                    previous=text(before[i1 + offset]),
                )
            )
        for index in range(i1 + paired, i2):
            changes.append(MemoryChange("removed", text(before[index]), index))
        for index in range(j1 + paired, j2):
            changes.append(MemoryChange("added", text(after[index]), index))
    return tuple(changes)


def apply_changes(entries: list[str], changes: Iterable[MemoryChange]) -> None:
    """Apply a revision's changes in their recorded coordinate systems, in place."""
    changes = tuple(changes)
    # Replacements and removals use the original positions; additions use the
    # resulting positions. Inserting first can make a removal hit a moved copy.
    for change in sorted(changes, key=lambda change: change.index, reverse=True):
        if change.op == "added":
            continue
        target = change.previous if change.op == "replaced" else change.text
        index = _position(entries, target, change.index)
        if index is None:
            continue
        if change.op == "removed":
            entries.pop(index)
        else:
            entries[index] = change.text
    for change in sorted(changes, key=lambda change: change.index):
        if change.op == "added":
            entries.insert(min(max(change.index, 0), len(entries)), change.text)


@dataclass(frozen=True)
class MemoryRevertConflict:
    """A change that cannot be taken back because a later change built on it.

    ``text`` is the entry text of the change; ``later`` lists the revisions
    that changed it since. ``missing`` says the revert needs that text but no
    entry reads it anymore; a strict revert also refuses a change whose text a
    later revision touched while the entry still reads it.
    """

    revision: int
    change: MemoryChange
    text: str
    later: tuple[int, ...]
    missing: bool = True


def later_touches(
    targets: Sequence[MemoryRevision],
    revisions: Sequence[MemoryRevision],
    *,
    exempt_positions: Collection[int],
) -> list[MemoryRevertConflict]:
    """Return a conflict for each change of *targets* a later revision touched.

    A later revision of the same scope touches a change when it adds, removes or
    replaces an entry whose text is the change's text (for a removal, the
    removed text), whether or not the change could still be taken back.
    Revisions in *exempt* never touch. Conflicts follow *targets* order.
    """
    conflicts: list[MemoryRevertConflict] = []
    for target in targets:
        for change in target.changes:
            later = tuple(
                revision.id
                for revision in revisions
                if revision.position > target.position
                and revision.scope == target.scope
                and revision.position not in exempt_positions
                and any(
                    item.text == change.text or item.previous == change.text
                    for item in revision.changes
                )
            )
            if later:
                conflicts.append(
                    MemoryRevertConflict(target.id, change, change.text, later, missing=False)
                )
    return conflicts


@dataclass(frozen=True)
class _TrackedEntry:
    text: str
    first_text: str
    identity: object = field(default_factory=object)


@dataclass(frozen=True)
class _RevisionEntries:
    revision_id: int
    before: tuple[_TrackedEntry, ...]
    after: tuple[_TrackedEntry, ...]


def _apply_tracked_changes(
    before: Sequence[_TrackedEntry], changes: Sequence[MemoryChange]
) -> list[_TrackedEntry]:
    """Replay positions while retaining each surviving occurrence's identity."""
    entries = list(before)
    for change in sorted(changes, key=lambda item: item.index, reverse=True):
        if change.op == "added":
            continue
        previous = change.previous if change.op == "replaced" else change.text
        index = _position([entry.text for entry in entries], previous, change.index)
        if index is not None:
            if change.op == "removed":
                entries.pop(index)
            else:
                entries[index] = replace(entries[index], text=change.text)
    for change in sorted(changes, key=lambda item: item.index):
        if change.op == "added":
            entries.insert(
                min(max(change.index, 0), len(entries)), _TrackedEntry(change.text, change.text)
            )
    return entries


def _replay_tracked_entries(
    links: MemoryRevisionLinks,
) -> tuple[dict[MemoryScope, list[_TrackedEntry]], dict[int, _RevisionEntries]]:
    """Derive occurrence identities, including restores recorded by earlier reverts.

    Nothing new is persisted: a revert's targets tell us which original entries
    it restored. A damaged/incomplete history or an old incorrect revert keeps
    its recorded state instead of inventing provenance that does not match it.
    """
    states: dict[MemoryScope, list[_TrackedEntry]] = {}
    snapshots: dict[int, _RevisionEntries] = {}
    for revision in links.rows:
        before = states.get(revision.scope, [])
        changes = revision.changes
        if revision.entries is not None:
            changes = diff_entries([entry.text for entry in before], revision.entries)
        after = _apply_tracked_changes(before, changes)
        targets = links.parents.get(revision.position)
        if targets is not None:
            restored = list(before)
            conflicts: list[MemoryRevertConflict] = []
            for target in sorted(targets, key=lambda item: item.position, reverse=True):
                conflicts.extend(_revert_entries(restored, target, snapshots))
            if not conflicts and [entry.text for entry in restored] == [
                entry.text for entry in after
            ]:
                after = restored
        snapshots[revision.position] = _RevisionEntries(revision.id, tuple(before), tuple(after))
        states[revision.scope] = after
    return states, snapshots


@dataclass
class MemoryRunEdit:
    """The resulting change to one Memory entry across consecutive edits of a Run."""

    scope: MemoryScope
    original: str | None
    text: str | None
    revisions: list[int]

    @property
    def kind(self) -> str:
        if self.original == self.text:
            return ""
        if self.original is None:
            return "added"
        return "removed" if self.text is None else "replaced"

    @property
    def shown(self) -> str:
        return self.text if self.text is not None else self.original or ""


def memory_edits_by_run(
    revisions: Sequence[MemoryRevision],
    wanted: Collection[str],
    *,
    agent_id: str | None = None,
    links: MemoryRevisionLinks | None = None,
) -> dict[str, list[MemoryRunEdit]]:
    """Group recorded edits by Run and entry occurrence, in first-edit order.

    Another writer touching the occurrence breaks the chain. A removal and a
    re-addition with the same text can cancel within a Run when nothing else
    touched that text in between.
    """
    runs = {
        revision.position: revision.run_id
        for revision in revisions
        if revision.kind == "edit"
        and revision.run_id is not None
        and revision.run_id in wanted
        and (agent_id is None or revision.agent_id == agent_id)
    }
    if not runs:
        return {}
    _, snapshots = _replay_tracked_entries(links or MemoryRevisionLinks(revisions))
    edits: dict[str, list[MemoryRunEdit]] = {}
    active: dict[object, tuple[str, MemoryRunEdit]] = {}
    removed: dict[tuple[MemoryScope, str], list[tuple[str, MemoryRunEdit]]] = {}
    for revision in revisions:
        run_id = runs.get(revision.position)
        scope = revision.scope
        snapshot = snapshots[revision.position]
        before = {entry.identity: entry.text for entry in snapshot.before}
        after = {entry.identity: entry.text for entry in snapshot.after}
        for identity in dict.fromkeys((*before, *after)):
            previous, current = before.get(identity), after.get(identity)
            if previous == current:
                continue
            continuation = active.pop(identity, None)
            for text in (previous, current):
                if text is not None:
                    pending = removed.get((scope, text))
                    if pending and pending[-1][0] != run_id:
                        del removed[scope, text]
            if run_id is None:
                continue
            if previous is None and current is not None:
                matching = removed.get((scope, current))
                if matching:
                    continuation = matching.pop()
            if continuation is not None and continuation[0] == run_id:
                edit = continuation[1]
                edit.text = current
                if edit.revisions[-1] != revision.id:
                    edit.revisions.append(revision.id)
            else:
                edit = MemoryRunEdit(scope, previous, current, [revision.id])
                edits.setdefault(run_id, []).append(edit)
            if current is not None:
                active[identity] = (run_id, edit)
            elif edit.original is not None:
                removed.setdefault((scope, edit.original), []).append((run_id, edit))
    return {run_id: [edit for edit in items if edit.kind] for run_id, items in edits.items()}


def _revert_entries(
    entries: list[_TrackedEntry],
    target: MemoryRevision,
    snapshots: dict[int, _RevisionEntries],
) -> list[MemoryRevertConflict]:
    """Undo one revision against current occurrences, preserving unrelated edits."""
    conflicts: list[MemoryRevertConflict] = []
    snapshot = snapshots[target.position]
    # A recorded revert's text-only diff may describe a different moved copy
    # than its semantic undo restored. Its reconstructed identities resolve
    # that ambiguity when this revert is itself taken back.
    changes = (
        _diff_values(snapshot.before, snapshot.after, lambda entry: entry.text)
        if target.kind == "revert"
        else target.changes
    )
    removals = [change for change in changes if change.op == "removed"]
    additions = sorted(
        (change for change in changes if change.op == "added"),
        key=lambda change: change.index,
    )
    before_text = [entry.text for entry in snapshot.before]
    after_text = [entry.text for entry in snapshot.after]
    positions = {entry.identity: index for index, entry in enumerate(entries)}
    undo: dict[int, _TrackedEntry | None] = {}
    for change in changes:
        if change.op == "removed":
            continue
        after_index = change.index
        previous: _TrackedEntry | None = None
        if change.op == "replaced":
            # Replacement positions refer to the state before this revision.
            after_index -= sum(item.index < change.index for item in removals)
            for added in additions:
                if added.index <= after_index:
                    after_index += 1
            before_index = _position(before_text, change.previous, change.index)
            if before_index is not None:
                previous = snapshot.before[before_index]
        resolved_after = _position(after_text, change.text, after_index)
        expected = snapshot.after[resolved_after] if resolved_after is not None else None
        position = positions.get(expected.identity) if expected is not None else None
        if (
            position is None
            or entries[position].text != change.text
            or (change.op == "replaced" and previous is None)
        ):
            later = _later_changes(snapshots, target.position, expected)
            if change.op == "replaced" or later.replaced:
                conflicts.append(MemoryRevertConflict(target.id, change, change.text, later.ids))
            continue
        if position in undo:
            # An incomplete or damaged revision can resolve two changes to
            # one occurrence. Popping it twice would remove its neighbor.
            conflicts.append(MemoryRevertConflict(target.id, change, change.text, ()))
            continue
        undo[position] = previous
    # Resolve occurrences before changing the list. A move removes its added
    # occurrence before restoring the original one, even when texts are equal.
    for position, previous in sorted(undo.items(), reverse=True):
        if previous is None:
            entries.pop(position)
        else:
            entries[position] = previous
    original = Counter(before_text)
    # A fact explicitly added back can satisfy a removal. An original neighbor
    # that later acquired its text is still a distinct surviving occurrence.
    original_text = {entry.identity: entry.text for entry in snapshot.before}
    remaining = Counter(
        entry.text
        for entry in entries
        if original_text.get(entry.identity, entry.first_text) == entry.text
    )
    for change in sorted(removals, key=lambda change: change.index):
        if remaining[change.text] >= original[change.text]:
            continue
        before_index = _position(before_text, change.text, change.index)
        if before_index is None:
            continue
        positions = {entry.identity: index for index, entry in enumerate(entries)}
        if snapshot.before[before_index].identity in positions:
            # This removal was already undone. A later replacement of that
            # restored occurrence must not be duplicated or overwritten.
            continue
        following = next(
            (
                positions[entry.identity]
                for entry in snapshot.before[before_index + 1 :]
                if entry.identity in positions
            ),
            None,
        )
        preceding = next(
            (
                positions[entry.identity]
                for entry in reversed(snapshot.before[:before_index])
                if entry.identity in positions
            ),
            None,
        )
        position = (
            following
            if following is not None
            else preceding + 1
            if preceding is not None
            else min(max(change.index, 0), len(entries))
        )
        entries.insert(position, snapshot.before[before_index])
        remaining[change.text] += 1
    return conflicts


def revert_revisions(
    states: dict[MemoryScope, list[str]],
    targets: Sequence[MemoryRevision],
    links: MemoryRevisionLinks,
) -> tuple[dict[MemoryScope, list[str]], list[MemoryRevertConflict]]:
    """Take the *targets* back from the current *states*, newest first.

    Added occurrences disappear, removed occurrences return beside their
    surviving neighbors and replacements regain their previous entries. An
    effect already gone needs nothing. Later edits of the same occurrence
    conflict; unrelated entries with identical text never stand in for it.
    """
    tracked, snapshots = _replay_tracked_entries(links)
    for scope, entries in states.items():
        before = tracked.get(scope, [])
        tracked[scope] = _apply_tracked_changes(
            before, diff_entries([entry.text for entry in before], entries)
        )
    conflicts: list[MemoryRevertConflict] = []
    for target in sorted(targets, key=lambda revision: revision.position, reverse=True):
        conflicts.extend(_revert_entries(tracked.setdefault(target.scope, []), target, snapshots))
    return {
        scope: [entry.text for entry in entries] for scope, entries in tracked.items()
    }, conflicts


@dataclass(frozen=True)
class _LaterChanges:
    ids: tuple[int, ...]
    replaced: bool


def _later_changes(
    snapshots: dict[int, _RevisionEntries], target_position: int, expected: _TrackedEntry | None
) -> _LaterChanges:
    ids: list[int] = []
    replaced = False
    if expected is not None:
        for position, snapshot in snapshots.items():
            if (
                position > target_position
                and expected in snapshot.before
                and expected not in snapshot.after
            ):
                ids.append(snapshot.revision_id)
                if any(entry.identity is expected.identity for entry in snapshot.after):
                    replaced = True
    return _LaterChanges(tuple(ids), replaced)


def _position(entries: Sequence[str], text: str | None, hint: int) -> int | None:
    if 0 <= hint < len(entries) and entries[hint] == text:
        return hint
    try:
        return entries.index(text) if text is not None else None
    except ValueError:
        return None


def _replay(log: _Log, through: int | None = None) -> None:
    """Reconstruct in file order, requiring fresh evidence after a missing revision."""
    numbers = None
    for revision in log.revisions:
        if revision.id > log.highest_id + 1:
            # Older histories can count backwards. A jump over numbers present
            # later in the file is not a gap in a sequential run. Keep the
            # normal path linear and never enumerate a possibly huge ID range.
            if numbers is None:
                numbers = sorted(row.id for row in log.revisions)
            if numbers[bisect_right(numbers, log.highest_id)] == revision.id:
                log.unverified.update(_SCOPES)
        log.highest_id = max(log.highest_id, revision.id)
        _advance(log, revision)
        if revision.id == through:
            break


def _advance(log: _Log, revision: MemoryRevision) -> None:
    if revision.entries is not None:
        state = list(revision.entries)
    else:
        state = list(log.states.get(revision.scope, []))
        apply_changes(state, revision.changes)
    log.states[revision.scope] = state
    # A skipped earlier revision can leave replay incomplete even when the
    # latest readable line claims the current file's hash. Sync must compare
    # what we actually reconstructed before deciding that no repair is needed.
    log.hashes[revision.scope] = _state_hash(state)
    if log.hashes[revision.scope] == revision.state:
        log.unverified.discard(revision.scope)
    else:
        log.unverified.add(revision.scope)


def _state_hash(entries: Sequence[str]) -> str:
    return hashlib.sha256("\n".join(entries).encode("utf-8")).hexdigest()[:16]


def _signature(path: Path) -> tuple[int, int, int, int] | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        from core.memory.memory import MemoryError

        raise MemoryError(f"failed to read Memory history {path}: {exc}") from exc
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def _modified_at(file: Path) -> str:
    try:
        moment = datetime.fromtimestamp(file.stat().st_mtime, UTC)
    except OSError:
        return utc_now_timestamp()
    return format_canonical_timestamp(moment)


def _parse_revision(line: bytes, position: int) -> MemoryRevision | None:
    """Return the revision one history line records, or ``None`` for any other line.

    Bytes that are not UTF-8, text that is not JSON, another format version and
    a missing or mistyped field all make a line unreadable; the history skips it.
    """
    try:
        data = json.loads(line.decode("utf-8"))
        if not isinstance(data, dict) or _integer(data.get("v")) != _FORMAT_VERSION:
            return None
        entries = data.get("entries")
        return MemoryRevision(
            id=_integer(data["id"]),
            position=position,
            at=_text(data["at"]),
            scope=_member(data["scope"], _SCOPES),
            kind=_member(data["kind"], _REVISION_KINDS),
            actor=_text(data["actor"]),
            state=_text(data["state"]),
            changes=tuple(_parse_change(item) for item in _array(data.get("changes", []))),
            entries=None if entries is None else tuple(_text(item) for item in _array(entries)),
            session_id=_optional_text(data.get("session_id")),
            run_id=_optional_text(data.get("run_id")),
            run_kind=_optional_text(data.get("run_kind")),
            reverts=tuple(_integer(item) for item in _array(data.get("reverts", []))),
            agent_id=_optional_text(data.get("agent_id")),
            revert_transaction=_optional_text(data.get("revert_transaction")),
        )
    # ValueError includes undecodable bytes and invalid JSON; RecursionError is
    # deeply nested JSON.
    except KeyError, TypeError, ValueError, RecursionError:
        return None


def _parse_change(data: Any) -> MemoryChange:
    if not isinstance(data, dict):
        raise ValueError("malformed Memory change")
    return MemoryChange(
        op=_member(data.get("op"), _CHANGE_OPS),
        text=_text(data["text"]),
        index=_integer(data["index"]),
        previous=_optional_text(data.get("previous")),
    )


def _member(value: Any, allowed: frozenset[str]) -> Any:
    if not isinstance(value, str) or value not in allowed:
        raise ValueError("unexpected value")
    return value


def _array(value: Any) -> list[Any]:
    if not isinstance(value, list):
        raise ValueError("expected a list")
    return value


def _integer(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("expected an integer")
    return value


def _text(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("expected text")
    # JSON escapes can construct a surrogate that was never valid UTF-8.
    value.encode("utf-8")
    return value


def _optional_text(value: Any) -> str | None:
    return None if value is None else _text(value)
