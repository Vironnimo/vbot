"""Plan, resume and settle Memory undo under the backend file and owner locks."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from core.memory import _revert_journal as journal
from core.memory._definitions import (
    _LOGGER,
    MemoryError,
    MemoryRevertError,
    MemoryRevertIncompleteError,
    MemoryRevertResult,
    MemoryScope,
    MemoryWriter,
    memory_file,
)
from core.memory._entries import _enforce_scope_budget, _log_mutation, _total
from core.memory._files import (
    _decode_entries,
    _encode_entries,
    _revert_file,
    _scope_states,
    _workspace_identity,
    _write_scopes,
)
from core.memory._history import (
    MemoryHistory,
    MemoryRevision,
    diff_entries,
)
from core.memory._revert_replay import later_touches, revert_revisions
from core.memory._revision_links import MemoryRevisionLinks
from core.utils.atomic import sync_directory
from core.utils.ids import new_id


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


def _pending(history: MemoryHistory, owner_id: str) -> journal.RevertIntent | None:
    path = history.revert_journal(owner_id)
    return journal.read_intent(path) if path is not None else None


@dataclass(frozen=True)
class MemoryRevert:
    history: MemoryHistory
    owner_id: str
    workspace: Path
    scopes: tuple[MemoryScope, ...]

    def finish(self, path: Path, intent: journal.RevertIntent) -> MemoryRevertResult:
        workspace = self.workspace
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
            recorded = self._record_reverts(intent, scopes)
            journal.retire_intent(path)
        except Exception as error:
            raise MemoryRevertIncompleteError(scopes, error, pending=True) from error
        for item in intent.scopes:
            if item.scope in scopes:
                before = _decode_entries(memory_file(workspace, item.scope), item.original)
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
        intent: journal.RevertIntent,
        scopes: Sequence[MemoryScope],
    ) -> tuple[MemoryRevision, ...]:
        recorded: list[MemoryRevision] = []
        writer = intent.writer
        for item in intent.scopes:
            scope = item.scope
            if scope not in scopes:
                continue
            before = _decode_entries(memory_file(self.workspace, scope), item.original)
            revision = self.history.record(
                self.owner_id,
                scope,
                kind="revert",
                actor=writer.actor,
                changes=diff_entries(before, item.entries),
                before=before,
                entries=item.entries,
                session_id=writer.session_id,
                run_id=writer.run_id,
                run_kind=writer.run_kind,
                agent_id=writer.agent_id if scope == "project" else None,
                reverts=item.revisions,
                revert_transaction=intent.transaction,
            )
            if revision is None:
                raise MemoryError("The Memory undo could not record its revision.")
            recorded.append(revision)
        return tuple(recorded)

    def prepare(
        self,
        revision_ids: Sequence[int],
        *,
        writer: MemoryWriter,
        strict: bool,
        related: Collection[int],
        publish_to: Path | None = None,
    ) -> journal.RevertIntent | None:
        """Load the matching intent or preflight a new revert under the owner locks."""
        history, agent_id, workspace = self.history, self.owner_id, self.workspace
        pending = _pending(history, agent_id)
        if pending is not None:
            if set(pending.revision_ids) != set(revision_ids):
                raise MemoryError("A Memory undo is pending. Retry the same revisions first.")
            return self.require_pending(pending)

        # Sync can assign the next revision number to an unobserved outside
        # edit. A missing target must never select that edit by accident.
        _require_revisions(history.revisions(agent_id), revision_ids)
        workspace_id = _workspace_identity(workspace)
        paths = {scope: memory_file(workspace, scope) for scope in self.scopes}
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
        changed = [scope for scope in self.scopes if reverted[scope] != current[scope]]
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

    def require_pending(self, pending: journal.RevertIntent) -> journal.RevertIntent:
        pending_scopes = tuple(item.scope for item in pending.scopes)
        if tuple(scope for scope in self.scopes if scope in pending_scopes) != pending_scopes:
            raise MemoryError("The pending Memory undo belongs to another scope.")
        revisions = self.history.revisions(self.owner_id)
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
            _scope_states(self.workspace, pending)
        return pending
