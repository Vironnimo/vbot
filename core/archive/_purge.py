"""Permanent deletion ("purge") of archive entries.

Every purge runs on the one ``archive`` worker, so two purges never overlap in
this process; the entry's compare-and-set state keeps restores out. A purge
first brings the usage ledger up to date (recorded usage outlives the Sessions;
when that fails, no entry changes), then claims its entries (``purging``), then
finishes an Agent archive's cleanup that did not complete, then deletes each
entry's member Sessions newest first, one transaction each, then its payload
trees, then an archived Agent's Agent Secret grants, then the entry. It holds no
compound mutation: an entry left ``purging`` by a failure, a stop request or a
crash keeps what is not deleted yet, and a later purge of it, manual or by the
retention sweep, continues.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from functools import partial
from typing import TYPE_CHECKING

from core.archive._operations import (
    cleanup_agent,
    cleanup_currents,
    cleanup_session_secrets,
    holds_agent_id_grants,
    private_agent_ids,
    prune_empty_parents,
    stored_path,
)
from core.archive._types import KeptEntry, PendingPurge, PurgedEntry, PurgeOutcome, SkippedPurge
from core.archive.errors import ArchivedSessionSecretsPendingError
from core.sessions import (
    ARCHIVE_KIND_AGENT,
    ARCHIVE_KIND_FILES,
    ARCHIVE_ROOT,
    ARCHIVE_STATE_ARCHIVED,
    ARCHIVE_STATE_PURGING,
    ARCHIVE_TREE_WORKSPACE,
    ArchiveEntry,
    ArchiveEntryBusyError,
    ArchiveEntryNotFoundError,
    ArchiveTree,
)
from core.utils.log_conditions import LoggedConditions
from core.utils.logging import get_logger
from core.utils.tree_move import remove_tree
from core.utils.workers import BoundedWorkerPool

if TYPE_CHECKING:
    from core.archive.archive import ArchiveServices

_LOGGER = get_logger("archive")

PURGE_WORKERS = BoundedWorkerPool(name="archive", max_workers=1)

# The reason a pending entry reports when a stop request ended its purge.
STOPPED = "stopped"
USAGE_IMPORT_FAILED = "usage_import_failed"
# The reason a skipped entry reports when another operation held it.
BUSY = "busy"

# One WARNING per entry and failure kind until that entry is purged, and one
# per data directory while the usage import keeps failing.
_FAILURES = LoggedConditions()


class _StoppedError(Exception):
    """A stop request ended a purge between two steps."""


class _IneligibleEntryError(Exception):
    def __init__(self, kept: KeptEntry | None = None) -> None:
        self.kept = kept


def user_folder_trees(entry: ArchiveEntry) -> tuple[ArchiveTree, ...]:
    """Recorded user folders and moved Workspaces whose original path is unknown."""
    marked = entry.facts.get("user_folders")
    named = (
        {path for path in marked if isinstance(path, str)} if isinstance(marked, list) else set()
    )
    return tuple(
        tree
        for tree in entry.trees
        if tree.path in named or (tree.role == ARCHIVE_TREE_WORKSPACE and not tree.source_path)
    )


def may_hold_user_folders(entry: ArchiveEntry) -> bool:
    """Whether the entry may hold folders the user owns rather than copies vBot made."""
    # A malformed marker or one naming a missing tree cannot prove that
    # retention or a bulk purge is allowed to erase the remaining payload.
    return (
        entry.kind == ARCHIVE_KIND_FILES
        or entry.facts.get("user_folders", []) != []
        or bool(user_folder_trees(entry))
    )


def kept_for_bulk(entry: ArchiveEntry) -> KeptEntry | None:
    """Describe a protected entry that bulk deletion must leave alone."""
    if entry.state == ARCHIVE_STATE_ARCHIVED and may_hold_user_folders(entry):
        return KeptEntry(
            entry.entry_id, "files" if entry.kind == ARCHIVE_KIND_FILES else "user_folders"
        )
    return None


type Eligibility = Callable[[ArchiveEntry], bool]


def _check_bulk_claim(entry: ArchiveEntry, *, eligible: Eligibility | None) -> None:
    if kept := kept_for_bulk(entry):
        raise _IneligibleEntryError(kept)
    if eligible is not None and not eligible(entry):
        raise _IneligibleEntryError


def purge_entries(
    services: ArchiveServices,
    entries: Sequence[ArchiveEntry],
    *,
    reason: str,
    actor: str,
    stopping: threading.Event | None = None,
    read_eligibility: Callable[[], Eligibility] | None = None,
    bulk: bool = False,
) -> PurgeOutcome:
    """Purge ``entries`` one after another; one that does not finish is reported pending.

    The usage ledger is brought up to date first; when that fails, nothing
    changes: an ``archived`` entry is skipped and stays restorable, one already
    ``purging`` stays pending. Then every entry is claimed, so an entry reported
    pending stays ``purging`` and is continued later. An entry another operation
    holds is skipped unchanged, and one that is no longer in the archive is
    reported gone. When ``stopping`` is set, the purge ends before the next
    Session or file it would delete. A bulk purge checks user folders and
    sweep eligibility on the current row inside the claim transaction.
    Read the policy after import and cleanup, outside the Session writer.
    """
    ledger = services.sessions.archive_ledger
    usage_import = ("usage_import", services.data_dir)
    try:
        # Recorded usage must reach the usage ledger before its Sessions go.
        services.import_usage()
    except Exception as error:
        if _FAILURES.started(usage_import, type(error).__name__):
            _LOGGER.warning(
                "Usage import before a purge failed; nothing was deleted: %s",
                error,
            )
        return PurgeOutcome(
            pending=tuple(
                PendingPurge(entry.entry_id, USAGE_IMPORT_FAILED)
                for entry in entries
                if entry.state == ARCHIVE_STATE_PURGING
            ),
            skipped=tuple(
                SkippedPurge(entry.entry_id, USAGE_IMPORT_FAILED, entry.state)
                for entry in entries
                if entry.state != ARCHIVE_STATE_PURGING
            ),
        )
    if _FAILURES.ended(usage_import):
        _LOGGER.info("Usage import before a purge no longer fails")
    claimed: list[ArchiveEntry] = []
    pending: list[PendingPurge] = []
    skipped: list[SkippedPurge] = []
    gone: list[str] = []
    kept: list[KeptEntry] = []
    for entry in entries:
        try:
            cleanup_session_secrets(services, entry)
            if bulk:
                eligible = read_eligibility() if read_eligibility is not None else None
                check = partial(_check_bulk_claim, eligible=eligible)
                claimed.append(ledger.begin_purge(entry.entry_id, check=check))
            else:
                claimed.append(ledger.begin_purge(entry.entry_id))
        except _IneligibleEntryError as error:
            if error.kept is not None:
                kept.append(error.kept)
        except ArchiveEntryNotFoundError:
            # Another operation deleted or restored it first: an expected outcome.
            _LOGGER.debug("Archive entry gone before its purge (entry=%s)", entry.entry_id)
            gone.append(entry.entry_id)
        except ArchiveEntryBusyError as error:
            _LOGGER.debug(
                "Archive entry not claimed for a purge (entry=%s state=%s)",
                entry.entry_id,
                error.state,
            )
            skipped.append(SkippedPurge(entry.entry_id, BUSY, error.state))
        except ArchivedSessionSecretsPendingError as error:
            _failed(entry.entry_id, error)
            if entry.state == ARCHIVE_STATE_PURGING:
                pending.append(PendingPurge(entry.entry_id, error.code))
            else:
                skipped.append(SkippedPurge(entry.entry_id, error.code, entry.state))
        except Exception as error:
            # The claim changed nothing; an entry already ``purging`` stays so.
            failure = _failed(entry.entry_id, error)
            if entry.state == ARCHIVE_STATE_PURGING:
                pending.append(PendingPurge(entry.entry_id, failure))
            else:
                skipped.append(SkippedPurge(entry.entry_id, failure, entry.state))
    purged: list[PurgedEntry] = []
    for entry in claimed:
        result = _purge_claimed(services, entry, reason=reason, actor=actor, stopping=stopping)
        if isinstance(result, PurgedEntry):
            purged.append(result)
        else:
            pending.append(result)
    return PurgeOutcome(tuple(purged), tuple(pending), tuple(skipped), tuple(gone), tuple(kept))


def _purge_claimed(
    services: ArchiveServices,
    entry: ArchiveEntry,
    *,
    reason: str,
    actor: str,
    stopping: threading.Event | None,
) -> PurgedEntry | PendingPurge:
    ledger = services.sessions.archive_ledger
    archive_root = services.data_dir / ARCHIVE_ROOT

    def check_stop() -> None:
        if stopping is not None and stopping.is_set():
            raise _StoppedError

    try:
        check_stop()
        if entry.cleanup_pending:
            if entry.kind == ARCHIVE_KIND_AGENT:
                cleanup_agent(services, entry)
            else:
                cleanup_currents(services, entry)
        while True:
            check_stop()
            if not ledger.purge_next_session(entry.entry_key):
                break
        for tree in entry.trees:
            check_stop()
            path = stored_path(services, tree.path)
            remove_tree(path, within=archive_root, stop=check_stop)
            prune_empty_parents(services, path)
        if entry.kind == ARCHIVE_KIND_AGENT:
            for agent_id in (entry.subject_id, *private_agent_ids(entry)):
                with services.agents.lifecycle_guard():
                    if holds_agent_id_grants(services, entry, agent_id):
                        # Kept for a restore that can no longer happen.
                        services.release_agent_secrets(agent_id)
        ledger.finish_purge(entry.entry_key)
    except _StoppedError:
        _LOGGER.debug("Archive entry purge stopped; it continues later (entry=%s)", entry.entry_id)
        return PendingPurge(entry.entry_id, STOPPED)
    except Exception as error:
        return PendingPurge(entry.entry_id, _failed(entry.entry_id, error))
    if _FAILURES.ended(entry.entry_id):
        _LOGGER.info("Archive entry purge no longer fails (entry=%s)", entry.entry_id)
    _LOGGER.info(
        "Archive entry purged (entry=%s kind=%s subject=%s sessions=%d reason=%s actor=%s)",
        entry.entry_id,
        entry.kind,
        entry.subject_id,
        entry.session_count,
        reason,
        actor,
    )
    return PurgedEntry(entry.entry_id, entry.kind, entry.subject_id, entry.session_count)


def _failed(entry_id: str, error: Exception) -> str:
    """Log a purge failure once per entry and failure kind; the failure's class."""
    failure = type(error).__name__
    if _FAILURES.started(entry_id, failure):
        _LOGGER.warning(
            "Archive entry could not be purged (entry=%s reason=%s): %s",
            entry_id,
            failure,
            error,
        )
    return failure
