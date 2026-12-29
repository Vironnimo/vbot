"""The Passage catalog of the disposable Passage index.

The Passage index (:mod:`core.recall.passage_index`) holds this catalog beside
its literal FTS tables and vectors. It records which Passages every indexed
Session's current view contains, with a freshness stamp ``(generation_id,
history_revision)`` per Session. The stamps hold for the Session history they
were taken from (``ChatSessionManager.history_id``); after a data snapshot
restore every Session is reread once.

A Passage is stored once per Recall scope (project and Agent), identified by
its text and exact boundaries, however many Sessions show it. A fork and its
origin build identical Passages over the history they share, so the shared
history is one set of rows. ``passage_views`` names every Session that shows a
Passage and whether the Session *owns* its canonical entry rather than
inheriting it. Windows never cross entry boundaries, so neither branch's
continuation can change the windows of their shared entries.

Search reports each Passage for one candidate Session, by the rule store search
applies to entries: the owner when it is a candidate, else the newest candidate
that shows the Passage (the largest creation order). A fork and its origin
therefore never both return the Passages they share, and history an origin no
longer shows (it edited it away, or was deleted) is reported for a descendant
that still shows it.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from core.database import (
    DatabaseError,
    DatabaseSpec,
    DatabaseUnavailableError,
    DisposableDatabase,
    projection_failure,
)
from core.recall.canonical import RecallScope
from core.recall.passages import PASSAGE_POLICY_VERSION, Passage, build_session_passages
from core.sessions import (
    ChatSessionManager,
    SessionAddress,
    SessionNotFoundError,
    SessionReadBatch,
    SessionReadCursor,
    SessionStoreCorruptError,
)
from core.sessions.search_content import index_spellings
from core.utils.file_status import exists_strict
from core.utils.log_conditions import LoggedConditions
from core.utils.logging import get_logger
from core.utils.timestamps import format_canonical_timestamp

SessionVersion = tuple[str, int]
_LOGGER = get_logger("recall")

# Stored for the identity/global scope (``project_id is None``): an empty string
# keeps the UNIQUE constraints reliable, because SQLite treats NULLs as distinct.
GLOBAL_SCOPE = ""
# A Recall write waits this long for the database before failing as busy.
WRITE_PATIENCE_S = 5.0
# Refresh derived metadata once without discarding already-paid vectors.
_CATALOG_POLICY_VERSION = 5

CATALOG_SCHEMA = """
CREATE TABLE indexed_sessions (
  session_ref INTEGER PRIMARY KEY,
  project_id TEXT NOT NULL,
  agent_id TEXT NOT NULL,
  session_id TEXT NOT NULL,
  generation_id TEXT NOT NULL,
  history_revision INTEGER NOT NULL,
  next_seq INTEGER,
  last_message_id TEXT,
  UNIQUE (project_id, agent_id, session_id)
) STRICT;

CREATE TABLE passages (
  passage_ref INTEGER PRIMARY KEY,
  project_id TEXT NOT NULL,
  agent_id TEXT NOT NULL,
  passage_key TEXT NOT NULL,
  passage_id TEXT NOT NULL,
  text_hash TEXT NOT NULL,
  text TEXT NOT NULL,
  fts_text TEXT,
  fts_token_text TEXT,
  start_message_id TEXT NOT NULL,
  end_message_id TEXT NOT NULL,
  start_timestamp TEXT NOT NULL,
  end_timestamp TEXT NOT NULL,
  start_role TEXT NOT NULL,
  end_role TEXT NOT NULL,
  start_offset INTEGER,
  source_length INTEGER,
  message_index INTEGER,
  starts_inside_word INTEGER NOT NULL DEFAULT 0,
  ends_inside_word INTEGER NOT NULL DEFAULT 0,
  UNIQUE (project_id, agent_id, passage_key)
) STRICT;

CREATE INDEX passages_by_text_hash ON passages (text_hash);
CREATE INDEX passages_needing_fts_text ON passages (passage_ref) WHERE fts_text IS NULL;
CREATE INDEX passages_needing_fts_tokens ON passages (passage_ref) WHERE fts_token_text IS NULL;
CREATE INDEX passages_by_ref_hash_length ON passages (passage_ref, text_hash, length(text));
CREATE INDEX passages_with_nul ON passages (text_hash) WHERE instr(text, char(0)) > 0;

CREATE TABLE passage_views (
  session_ref INTEGER NOT NULL,
  passage_ref INTEGER NOT NULL,
  owned INTEGER NOT NULL CHECK (owned IN (0, 1)),
  PRIMARY KEY (session_ref, passage_ref)
) STRICT, WITHOUT ROWID;

CREATE INDEX passage_views_by_passage ON passage_views (passage_ref, session_ref, owned);

CREATE TABLE catalog_history (
  history_id TEXT PRIMARY KEY
) STRICT, WITHOUT ROWID;
"""

# The Passages a set of indexed Sessions shows; the parameter is a JSON array of
# ``session_ref`` values.
VIEWED_BY_SESSIONS = (
    "SELECT passage_ref FROM passage_views WHERE session_ref IN (SELECT value FROM json_each(?))"
)

_PASSAGE_COLUMNS = (
    "passage_ref, passage_id, text, start_message_id, end_message_id, "
    "start_timestamp, end_timestamp, start_role, end_role, start_offset, source_length, "
    "message_index, passage_key, starts_inside_word, ends_inside_word"
)


def projection_version(layout_version: int) -> int:
    """The kernel projection version of a database that holds the catalog.

    It changes with the owner's layout version and with the Passage policy, so
    the kernel rebuilds the database when either changes. Both counters start at
    1 and only ever grow, so their sum starts at 1 and grows whenever either does.
    """
    return layout_version + PASSAGE_POLICY_VERSION - 1


def stored_scope(project_id: str | None) -> str:
    """Map a Recall project scope to the stored scope value."""
    return project_id if project_id is not None else GLOBAL_SCOPE


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def passage_key(passage: Passage) -> str:
    """Identity of a stored Passage: its id, text and exact boundaries.

    The id alone is insufficient because a growing tail window keeps its id.
    """
    fields: tuple[str, ...] = (
        passage.passage_id,
        text_hash(passage.text),
        passage.start_message_id,
        passage.end_message_id,
        passage.start_timestamp,
        passage.end_timestamp,
        passage.start_role,
        passage.end_role,
        str(passage.start_offset),
        str(passage.source_length),
        str(passage.message_index),
    )
    # Keep keys from older catalogs when both edges are genuine boundaries.
    # Otherwise identical windows may differ in the adjacent source characters.
    if any(passage.word_cuts):
        fields += tuple(str(int(cut)) for cut in passage.word_cuts)
    return hashlib.sha256("\0".join(fields).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class StoredPassage:
    """One indexed Passage with its exact canonical boundaries and text."""

    passage_ref: int
    passage_id: str
    text: str
    start_message_id: str
    end_message_id: str
    start_timestamp: str
    end_timestamp: str
    start_role: str
    end_role: str
    start_offset: int
    source_length: int
    message_index: int | None
    word_cuts: tuple[bool, bool]


def stored_passage(row: sqlite3.Row) -> StoredPassage:
    """Read a row that selected the catalog's Passage columns by name."""
    return StoredPassage(
        passage_ref=int(row["passage_ref"]),
        passage_id=str(row["passage_key"]),
        text=str(row["text"]),
        start_message_id=str(row["start_message_id"]),
        end_message_id=str(row["end_message_id"]),
        start_timestamp=str(row["start_timestamp"]),
        end_timestamp=str(row["end_timestamp"]),
        start_role=str(row["start_role"]),
        end_role=str(row["end_role"]),
        start_offset=int(row["start_offset"]),
        source_length=int(row["source_length"]),
        message_index=row["message_index"],
        word_cuts=(bool(row["starts_inside_word"]), bool(row["ends_inside_word"])),
    )


def passage_columns(alias: str) -> str:
    """The catalog's Passage columns for :func:`stored_passage`, qualified by *alias*."""
    return ", ".join(f"{alias}.{column.strip()}" for column in _PASSAGE_COLUMNS.split(","))


# -- Planning and applying a refresh ----------------------------------------------


@dataclass(frozen=True)
class SessionStamp:
    """A canonical version and its validated append position, when available."""

    version: SessionVersion
    cursor: SessionReadCursor | None
    session_ref: int


def _session_stamp(row: Sequence[Any]) -> SessionStamp:
    version = (str(row[0]), int(row[1]))
    cursor = SessionReadCursor(*version, int(row[2]), row[3]) if row[2] is not None else None
    return SessionStamp(version, cursor, int(row[4]))


@dataclass(frozen=True)
class SessionPassages:
    """Passages for one version: the complete set or a validated appended tail.

    ``owned`` holds, per Passage, whether its last Message is one of the
    Session's own entries. Incremental plans keep the previously stored views.
    """

    session_id: str
    previous: SessionVersion | None
    version: SessionVersion
    passages: tuple[Passage, ...]
    owned: tuple[bool, ...]
    cursor: SessionReadCursor | None = None
    incremental: bool = False


@dataclass(frozen=True)
class CatalogPlan:
    """Catalog changes that bring one scope's candidates up to date."""

    agent_id: str
    project: str
    pruned: tuple[tuple[str, SessionVersion], ...]
    changes: tuple[SessionPassages, ...]
    # A newly discovered Session has no catalog reference yet. It still
    # prevents a pass from recording completion until the read succeeds.
    deferred_refs: tuple[int | None, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not self.pruned and not self.changes


@dataclass(frozen=True)
class CatalogSelection:
    """Canonical versions selected for one indexing pass and any deferred reads."""

    scopes: Mapping[tuple[str | None, str], RecallScope]
    deferred_refs: tuple[int | None, ...]

    def includes(self, project: str, agent: str, session: str, version: SessionVersion) -> bool:
        scope = self.scopes.get((project or None, agent))
        return scope is not None and scope.candidates.get(session) == version


class SourceReadError(Exception):
    """A canonical Session read failed while planning a refresh.

    It never marks the index as damaged; :meth:`PassageCatalog.recovering`
    re-raises the original error.
    """

    def __init__(self, error: BaseException) -> None:
        super().__init__(str(error))
        self.error = error


def read_stamps(
    connection: sqlite3.Connection, *, agent_id: str, project: str
) -> dict[str, SessionStamp]:
    """Return versions and append cursors for one scope."""
    return {
        str(row[0]): _session_stamp(row[1:])
        for row in connection.execute(
            "SELECT session_id, generation_id, history_revision, next_seq, last_message_id, "
            "session_ref FROM indexed_sessions "
            "WHERE project_id = ? AND agent_id = ?",
            (project, agent_id),
        )
    }


def read_all_stamps(
    connection: sqlite3.Connection,
) -> dict[tuple[str, str], dict[str, SessionStamp]]:
    """Return every indexed Session's freshness stamp by stored ``(project, agent_id)`` scope."""
    stamps: dict[tuple[str, str], dict[str, SessionStamp]] = {}
    for row in connection.execute(
        "SELECT project_id, agent_id, session_id, generation_id, history_revision, "
        "next_seq, last_message_id, session_ref "
        "FROM indexed_sessions"
    ):
        stamps.setdefault((str(row[0]), str(row[1])), {})[str(row[2])] = _session_stamp(row[3:])
    return stamps


def is_current(scope: RecallScope, stamps: Mapping[str, SessionStamp]) -> bool:
    """Whether a scope's catalog already matches *scope*, so a refresh would change nothing.

    It does when every candidate's stamp equals its version and no indexed
    Session left the live scope.
    """
    return all(
        session_id in stamps and stamps[session_id].version == version
        for session_id, version in scope.candidates.items()
    ) and all(session_id in scope.live_session_ids for session_id in stamps)


def follows_history(connection: sqlite3.Connection, history_id: str) -> bool:
    """Whether the stored freshness stamps were taken from the Session history *history_id*."""
    row = connection.execute("SELECT history_id FROM catalog_history").fetchone()
    return row is not None and str(row[0]) == _history_token(history_id)


def _history_token(history_id: str) -> str:
    """Bind catalog freshness to canonical history and derived source metadata."""
    return f"{history_id}:catalog-{_CATALOG_POLICY_VERSION}"


def follow_history(connection: sqlite3.Connection, history_id: str) -> None:
    """Invalidate every freshness stamp unless they were taken from *history_id*.

    A data snapshot restore brings back older history, after which a Session
    can reach a stored ``(generation_id, history_revision)`` again with other
    content. A revision of -1 matches no live Session, so the next refresh
    rereads every Session and diffs its Passages by key: Passages of discarded
    history leave, unchanged ones keep their rows and vectors.
    """
    if follows_history(connection, history_id):
        return
    connection.execute(
        "UPDATE indexed_sessions SET history_revision = -1, next_seq = NULL, last_message_id = NULL"
    )
    connection.execute("DELETE FROM catalog_history")
    connection.execute(
        "INSERT INTO catalog_history (history_id) VALUES (?)", (_history_token(history_id),)
    )


def plan_refresh(
    sessions: ChatSessionManager,
    agent_id: str,
    project_id: str | None,
    scope: RecallScope,
    stamps: Mapping[str, SessionStamp],
    *,
    unreadable: LoggedConditions,
    recheck_live: bool = False,
) -> CatalogPlan:
    """Reread the candidates whose stamp changed and build their Passages.

    Runs off the Event Loop. Indexed Sessions that left the complete live scope
    are pruned; only the request's candidates are reconciled.
    """
    pruned = {session_id for session_id in stamps if session_id not in scope.live_session_ids}
    changes: list[SessionPassages] = []
    deferred: list[int | None] = []
    for session_id, version in sorted(scope.candidates.items()):
        stamp = stamps.get(session_id)
        previous = None if stamp is None else stamp.version
        if previous == version:
            continue
        cursor = None if stamp is None else stamp.cursor
        address = SessionAddress(project_id=project_id, agent_id=agent_id, session_id=session_id)
        try:
            # Canonical cursor validation distinguishes ordinary appends from
            # edits, takeover, recreation and materialized lineage changes.
            session = sessions.get(address)
            batch = session.load_since(cursor)
            incremental = cursor is not None and batch is not None
            if batch is None:
                batch = session.load_since(None)
        except SessionNotFoundError:
            # Vanished since the scope read: its rows describe no live Session.
            if previous is not None:
                pruned.add(session_id)
            continue
        except SessionStoreCorruptError:
            # This Session's stored rows failed to decode. Keep its old stamp
            # for a later repair. Its old texts cannot supply new embeddings.
            deferred.append(stamp.session_ref if stamp is not None else None)
            if unreadable.started(address):
                _LOGGER.warning(
                    "Skipped unreadable Session during Recall indexing (agent=%s session=%s)",
                    agent_id,
                    session_id,
                )
            continue
        if unreadable.ended(address):
            _LOGGER.info(
                "Restored Session reads for Recall (agent=%s session=%s)", agent_id, session_id
            )
        # The selection authorized only this generation and history. A replacement
        # may be Recall-hidden. Keep its old vectors for the next diff until a
        # later selection authorizes it (candidate_refs rejects stale stamps).
        if (
            batch is not None
            and (batch.cursor.generation_id, batch.cursor.history_revision) == version
        ):
            changes.append(_session_passages(session_id, previous, batch, incremental=incremental))
        else:
            deferred.append(stamp.session_ref if stamp is not None else None)
        # Don't hold two Sessions' full histories while loading the next batch.
        del batch
    if recheck_live and pruned:
        # Search selects its candidates before reading index stamps. Another
        # refresh may have added live Sessions after that selection.
        addresses = [SessionAddress(project_id, agent_id, session_id) for session_id in pruned]
        pruned.difference_update(
            address.session_id for address in sessions.existing_addresses(addresses)
        )
    return CatalogPlan(
        agent_id,
        stored_scope(project_id),
        tuple((session_id, stamps[session_id].version) for session_id in sorted(pruned)),
        tuple(changes),
        tuple(deferred),
    )


def _session_passages(
    session_id: str,
    previous: SessionVersion | None,
    batch: SessionReadBatch,
    *,
    incremental: bool,
) -> SessionPassages:
    passages: list[Passage] = []
    owned: list[bool] = []
    for message, stored_here, sequence in zip(
        batch.active_messages, batch.active_owned, batch.active_sequences, strict=True
    ):
        windows = [
            replace(window, message_index=sequence) for window in build_session_passages([message])
        ]
        passages.extend(windows)
        # Materialized copies belong to this storing Session for attribution,
        # while remaining before its audit fork point. Public ids may repeat.
        owned.extend([stored_here] * len(windows))
    return SessionPassages(
        session_id=session_id,
        previous=previous,
        version=(batch.cursor.generation_id, batch.cursor.history_revision),
        passages=tuple(passages),
        owned=tuple(owned),
        cursor=batch.cursor,
        incremental=incremental,
    )


def apply_plan(
    connection: sqlite3.Connection,
    plan: CatalogPlan,
    *,
    after_add: Callable[[sqlite3.Connection, list[int]], None] | None = None,
) -> list[int]:
    """Write *plan* in the caller's write transaction; return the Passages it added.

    A Session whose stamp moved since planning was refreshed by another writer
    and is skipped. A Passage no Session shows any longer is deleted.
    """
    released: set[int] = set()
    if plan.pruned:
        versions = dict(plan.pruned)
        released |= _delete_views(
            connection, plan.agent_id, plan.project, tuple(versions), expected_versions=versions
        )
    added: list[int] = []
    for change in plan.changes:
        added.extend(_apply_change(connection, plan, change, released))
    # Reuse vectors for unchanged text before old identity rows are removed.
    if added and after_add is not None:
        after_add(connection, added)
    _delete_unviewed(connection, released)
    return added


def _apply_change(
    connection: sqlite3.Connection,
    plan: CatalogPlan,
    change: SessionPassages,
    released: set[int],
) -> list[int]:
    stamp = connection.execute(
        "SELECT session_ref, generation_id, history_revision FROM indexed_sessions "
        "WHERE project_id = ? AND agent_id = ? AND session_id = ?",
        (plan.project, plan.agent_id, change.session_id),
    ).fetchone()
    current = None if stamp is None else (str(stamp[1]), int(stamp[2]))
    if current != change.previous:
        return []
    if stamp is None:
        # RETURNING rows are drained so the statement completes at once.
        (inserted_session,) = connection.execute(
            "INSERT INTO indexed_sessions "
            "(project_id, agent_id, session_id, generation_id, history_revision) "
            "VALUES (?, ?, ?, ?, ?) RETURNING session_ref",
            (plan.project, plan.agent_id, change.session_id, *change.version),
        ).fetchall()
        session_ref = int(inserted_session[0])
    else:
        session_ref = int(stamp[0])
        connection.execute(
            "UPDATE indexed_sessions SET generation_id = ?, history_revision = ? "
            "WHERE session_ref = ?",
            (*change.version, session_ref),
        )
    connection.execute(
        "UPDATE indexed_sessions SET next_seq = ?, last_message_id = ? WHERE session_ref = ?",
        (
            None if change.cursor is None else change.cursor.next_seq,
            None if change.cursor is None else change.cursor.last_message_id,
            session_ref,
        ),
    )
    existing = (
        {}
        if change.incremental
        else {
            str(row[0]): (int(row[1]), bool(row[2]), tuple(row[3:]))
            for row in connection.execute(
                "SELECT p.passage_key, v.passage_ref, v.owned, p.start_offset, p.source_length, "
                "p.message_index FROM passage_views AS v "
                "JOIN passages AS p ON p.passage_ref = v.passage_ref WHERE v.session_ref = ?",
                (session_ref,),
            )
        }
    )
    target: dict[str, tuple[Passage, bool]] = {}
    for passage, owned in zip(change.passages, change.owned, strict=True):
        key = passage_key(passage)
        previous = target.get(key)
        target[key] = (passage, owned or (previous is not None and previous[1]))
    for key, (passage_ref, _owned, _position) in existing.items():
        if key not in target:
            connection.execute(
                "DELETE FROM passage_views WHERE session_ref = ? AND passage_ref = ?",
                (session_ref, passage_ref),
            )
            released.add(passage_ref)
    added: list[int] = []
    for key, (passage, owned) in target.items():
        stored = existing.get(key)
        if stored is not None:
            position = (passage.start_offset, passage.source_length, passage.message_index)
            if stored[2] != position:
                connection.execute(
                    "UPDATE passages SET start_offset = ?, source_length = ?, message_index = ? "
                    "WHERE passage_ref = ?",
                    (*position, stored[0]),
                )
            if stored[1] != owned:
                connection.execute(
                    "UPDATE passage_views SET owned = ? WHERE session_ref = ? AND passage_ref = ?",
                    (int(owned), session_ref, stored[0]),
                )
            continue
        passage_ref = _insert_passage(connection, plan, key, passage, added)
        connection.execute(
            "INSERT INTO passage_views (session_ref, passage_ref, owned) VALUES (?, ?, ?) "
            "ON CONFLICT (session_ref, passage_ref) "
            "DO UPDATE SET owned = MAX(owned, excluded.owned)",
            (session_ref, passage_ref, int(owned)),
        )
    return added


def fts_overrides(text: str) -> tuple[str, str]:
    """Store only differences from the source and its folded spelling."""
    folded, tokens = index_spellings(text)
    return folded if folded != text else "", tokens if tokens != folded else ""


def _insert_passage(
    connection: sqlite3.Connection,
    plan: CatalogPlan,
    key: str,
    passage: Passage,
    added: list[int],
) -> int:
    """Return the stored Passage for *key*, inserting it when the scope has none."""
    inserted = connection.execute(
        """
        INSERT INTO passages (
          project_id, agent_id, passage_key, passage_id, text_hash, text, fts_text, fts_token_text,
          start_message_id, end_message_id, start_timestamp, end_timestamp,
          start_role, end_role, start_offset, source_length, message_index,
          starts_inside_word, ends_inside_word
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (project_id, agent_id, passage_key) DO NOTHING
        RETURNING passage_ref
        """,
        (
            plan.project,
            plan.agent_id,
            key,
            passage.passage_id,
            text_hash(passage.text),
            passage.text,
            *fts_overrides(passage.text),
            passage.start_message_id,
            passage.end_message_id,
            passage.start_timestamp,
            passage.end_timestamp,
            passage.start_role,
            passage.end_role,
            passage.start_offset,
            passage.source_length,
            passage.message_index,
            *passage.word_cuts,
        ),
    ).fetchall()
    if inserted:
        added.append(int(inserted[0][0]))
        return int(inserted[0][0])
    row = connection.execute(
        "SELECT passage_ref, start_offset, source_length, message_index FROM passages "
        "WHERE project_id = ? AND agent_id = ? AND passage_key = ?",
        (plan.project, plan.agent_id, key),
    ).fetchone()
    position = (passage.start_offset, passage.source_length, passage.message_index)
    if tuple(row[1:]) != position:
        connection.execute(
            "UPDATE passages SET start_offset = ?, source_length = ?, message_index = ? "
            "WHERE passage_ref = ?",
            (*position, int(row[0])),
        )
    return int(row[0])


def delete_sessions(
    connection: sqlite3.Connection,
    *,
    agent_id: str,
    project: str,
    session_ids: Sequence[str],
) -> None:
    """Remove Sessions with their views, and the Passages no Session shows any more."""
    _delete_unviewed(connection, _delete_views(connection, agent_id, project, session_ids))


def _delete_views(
    connection: sqlite3.Connection,
    agent_id: str,
    project: str,
    session_ids: Sequence[str],
    *,
    expected_versions: Mapping[str, SessionVersion] | None = None,
) -> set[int]:
    refs = [
        int(row[0])
        for row in connection.execute(
            "SELECT session_ref, session_id, generation_id, history_revision "
            "FROM indexed_sessions WHERE project_id = ? AND agent_id = ? "
            "AND session_id IN (SELECT value FROM json_each(?))",
            (project, agent_id, json.dumps(sorted(set(session_ids)))),
        )
        if expected_versions is None
        or expected_versions.get(str(row[1])) == (str(row[2]), int(row[3]))
    ]
    if not refs:
        return set()
    selected = json.dumps(refs)
    released = {
        int(row[0])
        for row in connection.execute(
            "DELETE FROM passage_views WHERE session_ref IN (SELECT value FROM json_each(?)) "
            "RETURNING passage_ref",
            (selected,),
        ).fetchall()
    }
    connection.execute(
        "DELETE FROM indexed_sessions WHERE session_ref IN (SELECT value FROM json_each(?))",
        (selected,),
    )
    return released


def _delete_unviewed(connection: sqlite3.Connection, passage_refs: set[int]) -> None:
    # Triggers of the owning database remove whatever it keeps per Passage.
    connection.executemany(
        "DELETE FROM passages WHERE passage_ref = ? "
        "AND NOT EXISTS (SELECT 1 FROM passage_views WHERE passage_ref = ?)",
        [(passage_ref, passage_ref) for passage_ref in sorted(passage_refs)],
    )


# -- Candidates and attribution ----------------------------------------------------


@dataclass(frozen=True)
class Candidates:
    """The request's candidate Sessions of one scope with their creation order."""

    agent_id: str
    project: str
    creation_orders: Mapping[str, int]
    versions: Mapping[str, SessionVersion]

    def missing_snapshot(self, refs: Mapping[int, tuple[str, int]]) -> str:
        """Bind a partial ranking to the exact Sessions it could not search.

        A later repair can make a Session searchable without changing its
        canonical revision, the vector pin, queue size or shared FTS corpus.
        """
        if len(refs) == len(self.versions):
            return ""
        missing = self.versions.keys() - {session_id for session_id, _ in refs.values()}
        return text_hash(json.dumps(sorted(missing)))

    @classmethod
    def of(cls, agent_id: str, project_id: str | None, scope: RecallScope) -> Candidates:
        return cls(
            agent_id,
            stored_scope(project_id),
            {session_id: scope.creation_orders[session_id] for session_id in scope.candidates},
            scope.candidates,
        )


def candidate_refs(
    connection: sqlite3.Connection, candidates: Candidates
) -> dict[int, tuple[str, int]]:
    """Map each indexed candidate's ``session_ref`` to its id and creation order."""
    rows = connection.execute(
        "SELECT session_ref, session_id, generation_id, history_revision "
        "FROM indexed_sessions WHERE project_id = ? "
        "AND agent_id = ? AND session_id IN (SELECT value FROM json_each(?))",
        (candidates.project, candidates.agent_id, json.dumps(sorted(candidates.creation_orders))),
    ).fetchall()
    return {
        int(row[0]): (str(row[1]), candidates.creation_orders[str(row[1])])
        for row in rows
        if candidates.versions[str(row[1])] == (str(row[2]), int(row[3]))
    }


def refs_parameter(refs: Mapping[int, Any]) -> str:
    """The JSON parameter of :data:`VIEWED_BY_SESSIONS` for *refs*."""
    return json.dumps(sorted(refs))


def reported_sessions(
    connection: sqlite3.Connection,
    passage_refs: Sequence[int],
    refs: Mapping[int, tuple[str, int]],
) -> dict[int, str]:
    """Map each Passage to the candidate Session its hit is reported for.

    The owner wins when it is a candidate, else the newest candidate that shows
    the Passage. A Passage no candidate shows is absent.
    """
    best: dict[int, tuple[int, int, str]] = {}
    for passage_ref, session_ref, owned in connection.execute(
        "SELECT passage_ref, session_ref, owned FROM passage_views "
        "WHERE passage_ref IN (SELECT value FROM json_each(?))",
        (json.dumps(sorted(set(passage_refs))),),
    ):
        candidate = refs.get(int(session_ref))
        if candidate is None:
            continue
        session_id, creation_order = candidate
        rank = (int(owned), creation_order, session_id)
        current = best.get(int(passage_ref))
        if current is None or rank > current:
            best[int(passage_ref)] = rank
    return {passage_ref: rank[2] for passage_ref, rank in best.items()}


def time_bounds(
    alias: str,
    since: datetime | None,
    until: datetime | None,
    excluded_times: tuple[tuple[datetime, datetime], ...] = (),
) -> tuple[list[str], list[str]]:
    """Conditions keeping Passages that overlap the requested period.

    Passage timestamps are the Session's canonical stored timestamps, whose text
    order is time order, so the bounds compare as canonical text.
    """
    conditions: list[str] = []
    parameters: list[str] = []
    for column, operator, bound in (
        ("end_timestamp", ">=", since),
        ("start_timestamp", "<=", until),
    ):
        if bound is None:
            continue
        conditions.append(f"{alias}.{column} {operator} ?")
        parameters.append(format_canonical_timestamp(bound))
    for start, stop in excluded_times:
        conditions.append(f"({alias}.start_timestamp < ? OR {alias}.end_timestamp >= ?)")
        parameters.extend((format_canonical_timestamp(start), format_canonical_timestamp(stop)))
    return conditions, parameters


# -- The database ------------------------------------------------------------------


class PassageCatalog:
    """A disposable Recall database that holds the Passage catalog.

    Operations run through the kernel's asynchronous variants, so no SQLite
    work blocks the Event Loop. The subclass adds its own tables and keeps them
    in step through :meth:`_after_add` and triggers on ``passages``.
    """

    def __init__(self, spec: DatabaseSpec) -> None:
        self._database = DisposableDatabase(spec)
        self._unreadable_sessions = LoggedConditions()

    @property
    def path(self) -> Path:
        return self._database.path

    async def exists(self) -> bool:
        """Check the index file without opening or creating a database."""
        try:
            return await self._database.run_async(exists_strict, self.path)
        except OSError as error:
            raise DatabaseUnavailableError("recall_index: cannot check the index file") from error

    async def read[T](self, operation: Callable[[sqlite3.Connection], T]) -> T:
        database = await self._database.get_async()
        return await database.read_async(operation)

    async def write[T](self, operation: Callable[[sqlite3.Connection], T]) -> T:
        database = await self._database.get_async()
        return await database.write_async(operation, patience_s=WRITE_PATIENCE_S)

    async def list_indexed_sessions(
        self, agent_id: str, project_id: str | None = None
    ) -> dict[str, SessionVersion]:
        """Return the freshness stamp of every indexed Session of one scope."""
        project = stored_scope(project_id)
        stamps = await self.read(
            lambda connection: read_stamps(connection, agent_id=agent_id, project=project)
        )
        return {session_id: stamp.version for session_id, stamp in stamps.items()}

    async def refresh(
        self,
        sessions: ChatSessionManager,
        agent_id: str,
        project_id: str | None,
        scope: RecallScope,
    ) -> None:
        """Bring the scope's candidates up to date in one write transaction.

        One stamp read finds indexed Sessions that left the scope and
        candidates whose ``(generation_id, history_revision)`` changed; only
        those are reread, and only their changed Passages and views are
        written. Stamps of another Session history (a restore) are invalidated
        first. A canonical read failure raises :class:`SourceReadError`.
        """
        project = stored_scope(project_id)
        stamps = await self._stamps(
            sessions.history_id,
            lambda connection: read_stamps(connection, agent_id=agent_id, project=project),
        )
        await self._refresh_scope(sessions, agent_id, project_id, scope, stamps, recheck_live=True)

    async def refresh_scopes(
        self,
        sessions: ChatSessionManager,
        select_scopes: Callable[[], Mapping[tuple[str | None, str], RecallScope]],
        *,
        proceed: Callable[[], bool] | None = None,
    ) -> CatalogSelection:
        """Bring the whole catalog in line with *scopes*, keyed ``(project_id, agent_id)``.

        *select_scopes* reads every scope whose Sessions the catalog keeps,
        after reading the stamps. A scope that is already current costs no
        further read; each other scope is refreshed as by
        :meth:`refresh`. Indexed scopes missing from *scopes* are then evicted
        in one transaction. Between scopes, a false *proceed* stops the
        refresh before the eviction. Keep the selected versions for checking
        queued texts and the references of Sessions deferred during refresh.
        """
        stamps = await self._stamps(sessions.history_id, read_all_stamps)
        # Stamps added after selection must never be used to prune against it.
        try:
            scopes = await sessions.run_async(select_scopes)
        except Exception as error:
            raise SourceReadError(error) from error
        deferred: list[int | None] = []
        for (project_id, agent_id), scope in scopes.items():
            if proceed is not None and not proceed():
                return CatalogSelection(scopes, tuple(deferred))
            indexed = stamps.pop((stored_scope(project_id), agent_id), {})
            deferred.extend(
                await self._refresh_scope(sessions, agent_id, project_id, scope, indexed)
            )
        if not stamps or (proceed is not None and not proceed()):
            return CatalogSelection(scopes, tuple(deferred))
        evicted = [
            CatalogPlan(
                agent_id,
                project,
                tuple((session_id, stamp.version) for session_id, stamp in sorted(indexed.items())),
                (),
            )
            for (project, agent_id), indexed in sorted(stamps.items())
        ]
        await self.write(lambda connection: [apply_plan(connection, plan) for plan in evicted])
        return CatalogSelection(scopes, tuple(deferred))

    async def _stamps[T](self, history_id: str, select: Callable[[sqlite3.Connection], T]) -> T:
        """Read stamps with *select* once they follow the Session history *history_id*.

        Stamps taken from another history (a restore) are invalidated first.
        """

        def current(connection: sqlite3.Connection) -> tuple[T] | None:
            return (select(connection),) if follows_history(connection, history_id) else None

        stamps = await self.read(current)
        if stamps is not None:
            return stamps[0]
        await self.write(lambda connection: follow_history(connection, history_id))
        return await self.read(select)

    async def _refresh_scope(
        self,
        sessions: ChatSessionManager,
        agent_id: str,
        project_id: str | None,
        scope: RecallScope,
        stamps: Mapping[str, SessionStamp],
        *,
        recheck_live: bool = False,
    ) -> tuple[int | None, ...]:
        """Reread the changed candidates of one scope and write the plan."""
        if is_current(scope, stamps):
            return ()
        try:
            plan = await sessions.run_async(
                plan_refresh,
                sessions,
                agent_id,
                project_id,
                scope,
                stamps,
                unreadable=self._unreadable_sessions,
                recheck_live=recheck_live,
            )
        except Exception as error:
            raise SourceReadError(error) from error
        await self.apply(plan)
        return plan.deferred_refs

    async def apply(self, plan: CatalogPlan) -> None:
        """Write *plan* in one transaction; an empty plan writes nothing."""
        if not plan.is_empty:
            await self.write(lambda connection: self._apply(connection, plan))

    def _apply(self, connection: sqlite3.Connection, plan: CatalogPlan) -> None:
        apply_plan(connection, plan, after_add=self._after_add)

    def _after_add(self, connection: sqlite3.Connection, passage_refs: list[int]) -> None:
        """Complete state a subclass keeps for newly stored Passages."""

    async def remove_session(self, agent_id: str, project_id: str | None, session_id: str) -> None:
        """Evict one Session and the Passages only it showed."""
        project = stored_scope(project_id)
        await self.write(
            lambda connection: delete_sessions(
                connection, agent_id=agent_id, project=project, session_ids=(session_id,)
            )
        )

    async def recovering[T](
        self,
        operation: Callable[[], Awaitable[T]],
        *,
        warning: Callable[[BaseException], None],
    ) -> T:
        """Run *operation* and retry once when damage caused a discard.

        The kernel discards for each distinct failure once per index instance.
        Contention and unavailability never discard. A canonical read failure
        propagates unchanged.
        """
        for attempt in range(2):
            try:
                return await operation()
            except SourceReadError as failure:
                raise failure.error from failure.error.__cause__
            except Exception as error:
                if attempt or not await self.discard_if_damaged(error):
                    raise
                warning(error)
        raise AssertionError("unreachable")

    async def discard_if_damaged(self, error: BaseException) -> bool:
        """Discard for new damage. Return whether the database was discarded."""
        if projection_failure(error) == "rebuild":
            with contextlib.suppress(DatabaseError):
                return await self._database.run_async(self._database.discard_for, error)
        return False

    def close(self) -> None:
        """Release the database; later operations fail as unavailable."""
        self._database.close()
