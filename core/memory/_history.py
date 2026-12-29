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

import hashlib
import os
import threading
from bisect import bisect_right
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

from core.memory._revert_replay import MemoryRevertConflict as MemoryRevertConflict
from core.memory._revert_replay import memory_edits_by_run as memory_edits_by_run
from core.memory._revision_changes import apply_changes, diff_entries
from core.memory._revision_codec import (
    _SCOPES,
    MemoryRevisionKind,
    _parse_revision,
    append_revision,
)
from core.memory._revision_codec import MemoryChange as MemoryChange
from core.memory._revision_codec import MemoryRevision as MemoryRevision
from core.utils.file_status import is_dir_strict
from core.utils.logging import get_logger
from core.utils.timestamps import format_canonical_timestamp, utc_now_timestamp

if TYPE_CHECKING:
    from core.memory.memory import MemoryScope

_LOGGER = get_logger("memory.history")

HISTORY_FILE_NAME = "memory-history.jsonl"
_REVERT_FILE_NAME = "memory-revert.json"


@dataclass
class _Log:
    """One history file as read: its revisions and each scope's current state."""

    signature: tuple[int, int, int, int] | None
    revisions: list[MemoryRevision] = field(default_factory=list)
    skipped_tail: bool = False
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
                revision = _parse_revision(
                    line, len(log.revisions), skipped_before=log.skipped_tail
                )
                if revision is None:
                    skipped += 1
                    log.skipped_tail = True
                    continue
                log.revisions.append(revision)
                log.skipped_tail = False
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
            skipped_before=log.skipped_tail,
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
        append_revision(path, revision)
        log.revisions.append(revision)
        log.skipped_tail = False
        _replay(log, start=revision.position)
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


def _replay(log: _Log, through: int | None = None, *, start: int = 0) -> None:
    """Reconstruct in file order, requiring fresh evidence after a missing revision."""
    numbers = None
    previous = log.revisions[start - 1].id if start else 0
    for position in range(start, len(log.revisions)):
        revision = log.revisions[position]
        # A damaged line locates the gap in append order even if numbering
        # restarted below a previous high-water mark.
        lower = previous if revision.skipped_before else log.highest_id
        if revision.id > lower + 1:
            # Older histories can start high and count backwards. Between
            # recorded high-water marks, a later row accounts only for its
            # own number, not every number in the jump. Count distinct ids
            # without enumerating a possibly huge missing range.
            if numbers is None:
                numbers = sorted({row.id for row in log.revisions})
            present = bisect_right(numbers, revision.id) - bisect_right(numbers, lower)
            if present == 1 or (revision.skipped_before and present < revision.id - lower):
                log.unverified.update(_SCOPES)
            elif present < revision.id - lower:
                # Mixed numbering is not evidence that a never-recorded
                # scope existed. Do not invent empty baselines for it, but
                # do not carry a previously recorded state across the hole.
                log.unverified.update(log.states)
        previous = revision.id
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
