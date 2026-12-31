"""The one disposable Passage index of Recall.

``<data>/recall/passage_index.sqlite`` is a disposable projection opened through
the kernel (``core/database``). It holds:

- the Passage catalog (:mod:`core.recall._passage_catalog`): which Passages every
  indexed Session's current view shows, with a freshness stamp per Session;
- two FTS5 tables over Passage text for literal search, a trigram table for
  substring matches and a word index for one- and two-character
  terms;
- a singleton header pinning the embedding space, one vector per Passage in a
  sqlite-vec ``vec0`` table, and ``pending_vectors``, the Passages still waiting
  for a vector;
- ``skipped_texts``, texts the embedding provider permanently rejected, and the
  indexer's bookkeeping (usage spent in the pinned space, last completed pass).

The catalog refresh is structural and complete for the Sessions it covers. A
trigger queues every new Passage; one whose text already has a vector in the
pinned space copies it at once and leaves the queue. Embedding drains the queue
outside any transaction (:mod:`core.recall.semantic_indexer`); storing a vector
serves every queued Passage with the same text. A change of embedding space
drops the vector table and queues every Passage again.
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from itertools import batched
from pathlib import Path
from typing import Any, cast, override

from core.database import APPLICATION_IDS, DISPOSABLE, DatabaseCorruptError, DatabaseSpec
from core.model_tasks import EmbeddingUsage
from core.recall._embedding_space import (
    _VECTOR_TABLE,
    _VECTOR_TRIGGER,
    INDEX_POLICY,
    PassageIndexError,
    SpaceMovedError,
    VectorHeader,
    _create_vector_trigger,
    _drop_vectors,
    _insert_vectors,
    _read_header,
    _read_pinned_header,
    _use_space,
    space_change_reason,
)
from core.recall._index_failures import _RestartError
from core.recall._index_spend import (
    IndexSpent,
    SpentMeasure,
    add_spent,
    ensure_indexer_state,
    read_spent,
)
from core.recall._knn import KnnMatches, _count_pending, _UnrankableVectorsError, nearest_passages
from core.recall._literal_passages import (
    _TOKEN_TABLE,
    _TRIGRAM_TABLE,
    TRIGRAM_RANKING,
    LiteralQuery,
    _matching_passages,
    literal_query,
)
from core.recall._passage_catalog import (
    CATALOG_SCHEMA,
    Candidates,
    CatalogSelection,
    PassageCatalog,
    StoredPassage,
    candidate_refs,
    delete_sessions,
    fts_overrides,
    projection_version,
    stored_scope,
)
from core.recall.recall import RecallSearchRequest
from core.secrets.agent_secrets import EMPTY_MASKER, SecretMasker
from core.utils.timestamps import format_canonical_timestamp

INDEX_DIR_NAME = "recall"
INDEX_FILE_NAME = "passage_index.sqlite"
# Bump when the index tables or the meaning of their rows change; the kernel
# discards and rebuilds an index built for another version.
_LAYOUT_VERSION = 1
# sqlite-vec rejects a vec0 KNN query whose ``k`` exceeds this limit.
KNN_MAX_K = 4096
_VECTOR_REUSE_BATCH = 64

_INDEX_SCHEMA = """
CREATE TABLE passage_rank_revision (
  singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
  revision TEXT NOT NULL
) STRICT;

CREATE TABLE store_header (
  singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
  provider_id TEXT NOT NULL,
  model_id TEXT NOT NULL,
  response_model_id TEXT NOT NULL,
  space_fingerprint TEXT NOT NULL,
  index_policy TEXT NOT NULL,
  dimension INTEGER NOT NULL CHECK (dimension > 0),
  generation TEXT NOT NULL DEFAULT ''
) STRICT;

CREATE TABLE skipped_texts (
  text_hash TEXT PRIMARY KEY,
  reason TEXT NOT NULL,
  skipped_at TEXT NOT NULL,
  provisional_binding TEXT
) STRICT;

CREATE TABLE indexer_state (
  singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
  requests INTEGER NOT NULL,
  token_reports INTEGER NOT NULL,
  input_tokens INTEGER NOT NULL,
  total_tokens INTEGER NOT NULL,
  cost_reports INTEGER NOT NULL,
  cost REAL NOT NULL,
  last_completed_at TEXT,
  classified_requests INTEGER NOT NULL DEFAULT 0,
  measured_characters INTEGER NOT NULL DEFAULT 0,
  measured_tokens INTEGER NOT NULL DEFAULT 0,
  priced_tokens INTEGER NOT NULL DEFAULT 0,
  priced_cost REAL NOT NULL DEFAULT 0.0,
  unpriced_tokens INTEGER NOT NULL DEFAULT 0,
  unpriced_characters INTEGER NOT NULL DEFAULT 0,
  invalid_token_sums INTEGER NOT NULL DEFAULT 0
) STRICT;
"""

# Check these before recreating them. Schema reconciliation alone would
# restore the triggers without accounting for missed writes.
_ADVANCE_RANK = (
    "INSERT INTO passage_rank_revision (singleton, revision) "
    "VALUES (1, lower(hex(randomblob(16)))) "
    "ON CONFLICT (singleton) DO UPDATE SET revision = excluded.revision"
)
_RANK_TRIGGERS = {
    f"passages_rank_{event.lower()}": (
        f"CREATE TRIGGER passages_rank_{event.lower()} AFTER {event} ON passages BEGIN "
        f"{_ADVANCE_RANK}; END"
    )
    for event in ("INSERT", "DELETE")
}

_QUEUE_SCHEMA = {
    "pending_vectors": """
        CREATE TABLE pending_vectors (
          passage_ref INTEGER PRIMARY KEY
        ) STRICT
    """,
    "passages_queue_vector": """
        CREATE TRIGGER passages_queue_vector AFTER INSERT ON passages BEGIN
          INSERT INTO pending_vectors (passage_ref) VALUES (new.passage_ref);
        END
    """,
    "passages_unqueue_vector": """
        CREATE TRIGGER passages_unqueue_vector AFTER DELETE ON passages BEGIN
          DELETE FROM pending_vectors WHERE passage_ref = old.passage_ref;
        END
    """,
}

# FTS5 tables are virtual, which the kernel's declared schema cannot hold, so
# they are created on open together with the triggers that keep them in step
# with ``passages``. Passage rows never change after insertion.
_FTS_TABLES = {
    _TRIGRAM_TABLE: (
        f"CREATE VIRTUAL TABLE {_TRIGRAM_TABLE} USING fts5("
        "text, content='passages_fts_source', content_rowid='passage_ref', tokenize='trigram')"
    ),
    _TOKEN_TABLE: (
        f"CREATE VIRTUAL TABLE {_TOKEN_TABLE} USING fts5("
        "text, content='passages_fts_token_source', content_rowid='passage_ref', tokenize='ascii')"
    ),
}
_FTS_TRIGGERS = {
    "passages_fts_insert": f"""
        CREATE TRIGGER passages_fts_insert AFTER INSERT ON passages BEGIN
          INSERT INTO {_TRIGRAM_TABLE}(rowid, text)
            VALUES (new.passage_ref, COALESCE(NULLIF(new.fts_text,''),new.text));
          INSERT INTO {_TOKEN_TABLE}(rowid, text)
            VALUES (new.passage_ref,
              COALESCE(NULLIF(new.fts_token_text,''),NULLIF(new.fts_text,''),new.text));
        END
    """,
    "passages_fts_delete": f"""
        CREATE TRIGGER passages_fts_delete AFTER DELETE ON passages BEGIN
          INSERT INTO {_TRIGRAM_TABLE}({_TRIGRAM_TABLE}, rowid, text)
            VALUES ('delete', old.passage_ref, COALESCE(NULLIF(old.fts_text,''),old.text));
          INSERT INTO {_TOKEN_TABLE}({_TOKEN_TABLE}, rowid, text)
            VALUES ('delete', old.passage_ref,
              COALESCE(NULLIF(old.fts_token_text,''),NULLIF(old.fts_text,''),old.text));
        END
    """,
}


def _cosine_blob(vector: Sequence[float]) -> bytes:
    # Positive scaling preserves cosine and keeps float32 products in range.
    scale = max(map(abs, vector), default=0.0)
    if not scale or not all(map(math.isfinite, vector)):
        raise PassageIndexError("cosine search requires a finite, nonzero embedding")
    return cast(bytes, _sqlite_vec().serialize_float32([value / scale for value in vector]))


@dataclass(frozen=True)
class IndexCounts:
    """Distinct stored Passages by embedding state, and the size of what waits.

    ``waiting_texts`` and ``waiting_characters`` count each waiting text once,
    as the provider receives it.
    """

    indexed: int = 0
    waiting: int = 0
    skipped: int = 0
    waiting_texts: int = 0
    waiting_characters: int = 0


def index_path(data_dir: Path) -> Path:
    """The Passage index file inside *data_dir*."""
    return data_dir / INDEX_DIR_NAME / INDEX_FILE_NAME


def _sqlite_vec() -> Any:
    """The sqlite-vec package, imported on first use: importing it imports numpy."""
    import sqlite_vec  # type: ignore[import-untyped]

    return sqlite_vec


def _load_sqlite_vec(connection: sqlite3.Connection) -> None:
    connection.enable_load_extension(True)
    try:
        _sqlite_vec().load(connection)
    finally:
        connection.enable_load_extension(False)


def _prepare_indexes(connection: sqlite3.Connection) -> None:
    """Repair missing FTS and vector objects without discarding valid embeddings."""
    sources = {"passages_fts_source", "passages_fts_token_source"}
    fts_names = [*sources, *_FTS_TABLES, *_FTS_TRIGGERS, *_RANK_TRIGGERS]
    names = [*fts_names, _VECTOR_TABLE, _VECTOR_TRIGGER, *_QUEUE_SCHEMA]
    present = {
        str(row[0])
        for row in connection.execute(
            f"SELECT name FROM sqlite_master WHERE name IN ({', '.join('?' for _ in names)})",
            names,
        )
    }
    # Old writers can still insert Passages. Their NULL marker makes this
    # upgrade idempotent after a downgrade; it never invalidates existing vectors.
    pending = connection.execute(
        "SELECT 1 FROM passages WHERE fts_text IS NULL "
        "UNION ALL SELECT 1 FROM passages WHERE fts_token_text IS NULL LIMIT 1"
    ).fetchone()
    has_revision = connection.execute(
        "SELECT 1 FROM passage_rank_revision WHERE singleton = 1"
    ).fetchone()
    fts_ready = present.issuperset(fts_names) and not pending and has_revision is not None
    repair_vectors = _VECTOR_TABLE in present and _VECTOR_TRIGGER not in present
    repair_queue = not present.issuperset(_QUEUE_SCHEMA)
    if fts_ready and not repair_vectors and not repair_queue:
        return
    connection.execute("BEGIN IMMEDIATE")
    try:
        for name, sql in _QUEUE_SCHEMA.items():
            if name not in present:
                connection.execute(sql)
        if repair_vectors:
            # A deleted Passage's rowid can already belong to a new one.
            # Only a working insert trigger makes reused rows distinguishable.
            stale = (
                " WHERE rowid NOT IN (SELECT passage_ref FROM passages) "
                "OR rowid IN (SELECT passage_ref FROM pending_vectors)"
                if {"passages_queue_vector", "pending_vectors"} <= present
                else ""
            )
            removed = connection.execute(f"DELETE FROM {_VECTOR_TABLE}{stale}").rowcount
            if removed:
                # The ranking changed even though the pending count did not.
                connection.execute(
                    "UPDATE store_header SET generation = lower(hex(randomblob(16)))"
                )
            _create_vector_trigger(connection)
        if repair_queue:
            connection.execute(
                "DELETE FROM pending_vectors WHERE passage_ref NOT IN "
                "(SELECT passage_ref FROM passages)"
            )
            missing = (
                f" WHERE passage_ref NOT IN (SELECT rowid FROM {_VECTOR_TABLE})"
                if _VECTOR_TABLE in present
                else ""
            )
            connection.execute(
                "INSERT OR IGNORE INTO pending_vectors (passage_ref) "
                f"SELECT passage_ref FROM passages{missing}"
            )
        # A missing trigger leaves both tables with unknown gaps or stale
        # postings. Recreating the trigger alone would only fix future writes.
        if not sources <= present or pending or not _FTS_TRIGGERS.keys() <= present:
            for trigger in _FTS_TRIGGERS:
                connection.execute(f"DROP TRIGGER IF EXISTS {trigger}")
            for table in _FTS_TABLES:
                connection.execute(f"DROP TABLE IF EXISTS {table}")
            connection.execute(
                "CREATE VIEW IF NOT EXISTS passages_fts_source AS SELECT passage_ref, "
                "COALESCE(NULLIF(fts_text,''),text) AS text FROM passages"
            )
            connection.execute(
                "CREATE VIEW IF NOT EXISTS passages_fts_token_source AS SELECT passage_ref, "
                "COALESCE(NULLIF(fts_token_text,''),NULLIF(fts_text,''),text) AS text FROM passages"
            )
            for field in ("fts_text", "fts_token_text"):
                while rows := connection.execute(
                    f"SELECT passage_ref,text FROM passages WHERE {field} IS NULL LIMIT 512"
                ).fetchall():
                    connection.executemany(
                        "UPDATE passages SET fts_text = ?, fts_token_text = ? "
                        "WHERE passage_ref = ?",
                        ((*fts_overrides(text), ref) for ref, text in rows),
                    )
            present.difference_update((*_FTS_TABLES, *_FTS_TRIGGERS))
        for name, sql in _FTS_TABLES.items():
            if name not in present:
                connection.execute(sql)
                connection.execute(f"INSERT INTO {name}({name}) VALUES ('rebuild')")
        for name, sql in (_FTS_TRIGGERS | _RANK_TRIGGERS).items():
            if name not in present:
                connection.execute(sql)
        # A rebuild can change BM25 scores. A missing rank trigger can
        # leave an old cursor valid despite an earlier corpus change.
        if not fts_ready:
            connection.execute(_ADVANCE_RANK)
        connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise


def passage_index_database_spec(path: Path) -> DatabaseSpec:
    """Declare the disposable Passage index at ``path``."""
    return DatabaseSpec(
        name="recall_index",
        path=path,
        profile=DISPOSABLE,
        application_id=APPLICATION_IDS["recall_index"],
        format_generation=1,
        schema_sql=CATALOG_SCHEMA + _INDEX_SCHEMA,
        projection_version=projection_version(_LAYOUT_VERSION),
        after_open=_prepare_indexes,
        connection_setup=_load_sqlite_vec,
    )


def _masked_embedding_texts(
    connection: sqlite3.Connection, rows: list[sqlite3.Row], masker: SecretMasker
) -> list[tuple[str, str]]:
    """Mask before cutting a Message into passages, retaining its original vector keys."""
    result: dict[str, str] = {}
    split: dict[tuple[int, int | None, str, int], list[sqlite3.Row]] = {}
    for row in rows:
        text = row["text"]
        if row["start_offset"] == 0 and len(text) == row["source_length"]:
            result[row["text_hash"]] = masker.mask(text)
            continue
        # Reconstruct the Message from the same authorized view as the queued window.
        key = (
            row["session_ref"],
            row["message_index"],
            row["start_message_id"],
            row["source_length"],
        )
        split.setdefault(key, []).append(row)

    for key, windows in split.items():
        parts: list[str] = []
        covered = 0
        previous = ""
        for offset, text in connection.execute(
            "SELECT p.start_offset, p.text FROM passage_views v "
            "JOIN passages p ON p.passage_ref = v.passage_ref "
            "WHERE v.session_ref = ? AND p.message_index IS ? AND p.start_message_id = ? "
            "AND p.source_length = ? ORDER BY p.start_offset",
            key,
        ):
            overlap = covered - offset
            if not 0 <= overlap <= len(text) or not previous.endswith(text[:overlap]):
                raise DatabaseCorruptError("recall_index: inconsistent Message windows")
            parts.append(text[overlap:])
            covered = offset + len(text)
            previous = text
        if covered != key[-1]:
            raise DatabaseCorruptError("recall_index: incomplete Message windows")
        source = "".join(parts)
        project = masker.slice_projector(source)
        for row in windows:
            start = row["start_offset"]
            result[row["text_hash"]] = project(start, start + len(row["text"]))
    return [(row["text_hash"], result[row["text_hash"]]) for row in rows]


class PassageIndex(PassageCatalog):
    """The Passage catalog with literal FTS and vectors in one pinned embedding space."""

    def __init__(
        self, data_dir: Path, *, secret_masker: Callable[[], SecretMasker] = lambda: EMPTY_MASKER
    ) -> None:
        self.data_dir = data_dir
        self._secret_masker = secret_masker
        super().__init__(passage_index_database_spec(index_path(data_dir)))

    # -- Embedding space -----------------------------------------------------------

    async def read_header(self) -> VectorHeader | None:
        """Return the pinned embedding space; ``None`` before the first vector space.

        A pinned space without its vector table is damage the owner rebuilds.
        """
        return await self.read(_read_pinned_header)

    async def use_space(self, header: VectorHeader) -> bool:
        """Pin *header*'s embedding space; ``True`` when that dropped every vector.

        Another space's vectors are unusable, so its vector table is replaced
        and every stored Passage is queued for embedding again. Skipped texts
        and spent usage belong to the old space and are cleared.
        """
        return await self.write(lambda connection: _use_space(connection, header))

    async def use_observed_space(
        self, header: VectorHeader | None, observed: VectorHeader | None
    ) -> bool:
        """Pin a space or clear an obsolete pin only while the observed generation holds."""
        observed_generation = observed.generation if observed is not None else None

        def pin(connection: sqlite3.Connection) -> bool:
            current = _read_header(connection)
            if current == header:
                return False
            current_generation = current.generation if current is not None else None
            if current_generation != observed_generation:
                raise SpaceMovedError("the pinned embedding space changed during embedding")
            if header is None:
                _drop_vectors(connection)
                return True
            return _use_space(connection, header)

        return await self.write(pin)

    async def reset_vectors(self) -> None:
        """Drop every vector, skipped text and spent usage; queue every Passage again.

        The next embedding pins its space anew.
        """
        await self.write(_drop_vectors)

    @override
    def _after_add(self, connection: sqlite3.Connection, passage_refs: list[int]) -> None:
        # A new Passage whose text already has a vector reuses it instead of
        # waiting for the provider.
        if _read_header(connection) is None:
            return
        queued: dict[str, list[sqlite3.Row]] = {}
        for row in connection.execute(
            "SELECT p.passage_ref, p.project_id, p.agent_id, p.text_hash, p.start_timestamp, "
            "p.end_timestamp FROM pending_vectors AS q "
            "JOIN passages AS p ON p.passage_ref = q.passage_ref "
            "WHERE q.passage_ref IN (SELECT value FROM json_each(?))",
            (json.dumps(passage_refs),),
        ).fetchall():
            queued.setdefault(str(row["text_hash"]), []).append(row)
        # Fetch one exemplar per hash, finishing each bounded read before
        # writing the copied vectors and removing them from pending_vectors.
        for hashes in batched(queued, _VECTOR_REUSE_BATCH, strict=False):
            for text_hash, embedding in connection.execute(
                f"SELECT hashes.value, v.embedding FROM json_each(?) AS hashes "
                f"CROSS JOIN {_VECTOR_TABLE} AS v WHERE v.rowid = ("
                "SELECT p.passage_ref FROM passages AS p WHERE p.text_hash = hashes.value "
                "AND NOT EXISTS (SELECT 1 FROM pending_vectors WHERE passage_ref = p.passage_ref) "
                "LIMIT 1)",
                (json.dumps(hashes),),
            ).fetchall():
                _insert_vectors(connection, queued[text_hash], embedding)

    # -- The embedding queue -------------------------------------------------------

    async def pending_texts(
        self, *, limit: int, selection: CatalogSelection | None = None
    ) -> list[tuple[str, str]]:
        """Return up to *limit* distinct ``(text_hash, text)`` still waiting for a vector.

        Newest Passages come first. A stale view alone cannot supply a text,
        but another Session can still have a current view of the same Passage.
        """

        def select(connection: sqlite3.Connection) -> list[tuple[str, str]]:
            visible, deferred = _queue_visibility(selection)
            # CROSS JOIN keeps the queue first even when SQLite prefers the
            # catalog's text-hash index for GROUP BY. Sort only identifiers and
            # timestamps; carrying every text through that sort makes a full
            # rebuild expensive. MAX picks the newest row's bare passage_ref.
            rows = connection.execute(
                f"""
                WITH next_texts AS MATERIALIZED (
                    SELECT p.text_hash, p.passage_ref, MAX(p.end_timestamp) AS newest
                    FROM pending_vectors AS q
                    CROSS JOIN passages AS p ON p.passage_ref = q.passage_ref
                    WHERE p.text_hash NOT IN (SELECT text_hash FROM skipped_texts)
                    {visible}
                    GROUP BY p.text_hash
                    ORDER BY newest DESC, p.text_hash
                    LIMIT :limit
                )
                SELECT n.text_hash, p.text, p.start_offset, p.source_length, p.message_index,
                       p.start_message_id, s.session_ref, s.project_id, s.agent_id, s.session_id,
                       s.generation_id, s.history_revision FROM next_texts AS n
                JOIN passages AS p ON p.passage_ref = n.passage_ref
                LEFT JOIN indexed_sessions AS s ON s.session_ref = (
                    SELECT session_ref FROM passage_views WHERE passage_ref = n.passage_ref
                    AND session_ref NOT IN (SELECT value FROM json_each(:deferred)) LIMIT 1
                )
                ORDER BY n.newest DESC, n.text_hash
                """,
                {"limit": limit, "deferred": deferred},
            ).fetchall()
            for row in rows:
                if row["session_ref"] is None:
                    raise DatabaseCorruptError("recall_index: pending Passage has no Session view")
                # A concurrent search can queue a Session after the initial
                # stamp read. Refresh again before sending unselected text.
                if selection is not None and not selection.includes(
                    row["project_id"],
                    row["agent_id"],
                    row["session_id"],
                    (row["generation_id"], row["history_revision"]),
                ):
                    raise _RestartError()
            masker = self._secret_masker()
            if not masker:
                return [(row["text_hash"], row["text"]) for row in rows]
            return _masked_embedding_texts(connection, rows, masker)

        return await self.read(select)

    async def pending_text_count(self, selection: CatalogSelection) -> int:
        """How many distinct texts can this pass embed, including its first batch?"""
        visible, deferred = _queue_visibility(selection)

        def count(connection: sqlite3.Connection) -> int:
            row = connection.execute(
                f"""
                SELECT COUNT(DISTINCT p.text_hash)
                FROM pending_vectors AS q
                CROSS JOIN passages AS p ON p.passage_ref = q.passage_ref
                WHERE p.text_hash NOT IN (SELECT text_hash FROM skipped_texts)
                {visible}
                """,
                {"deferred": deferred},
            ).fetchone()
            return int(row[0])

        return await self.read(count)

    async def count_pending(
        self,
        candidates: Candidates,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> int:
        """Count the candidates' Passages in the period still waiting for a vector.

        Skipped texts never get a vector in this space and do not count.
        """

        return await self.read(
            lambda connection: _count_pending(
                connection, candidate_refs(connection, candidates), since, until
            )
        )

    async def store_vectors(
        self,
        header: VectorHeader,
        vectors: Mapping[str, Sequence[float]],
        *,
        usage: EmbeddingUsage | None = None,
        characters: int = 0,
    ) -> bool:
        """Store one vector per text hash for every Passage still waiting for it.

        *usage* adds to the spent usage of the space; *characters* is the length
        of the texts it embedded. Returns ``False``, storing nothing, when the
        pinned space is no longer *header*'s: the vectors belong to a space the
        index has left.
        """

        def serialize() -> dict[str, bytes]:
            blobs: dict[str, bytes] = {}
            for text_hash, vector in vectors.items():
                if len(vector) != header.dimension:
                    raise PassageIndexError(
                        f"vector length {len(vector)} does not match pinned dimension "
                        f"{header.dimension} for model {header.provider_id}/{header.model_id}"
                    )
                blobs[text_hash] = _cosine_blob(vector)
            return blobs

        serialized = await self._database.run_async(serialize)

        def store(connection: sqlite3.Connection) -> bool:
            if _read_header(connection) != header:
                return False
            for text_hash, embedding in serialized.items():
                rows = connection.execute(
                    "SELECT p.passage_ref, p.project_id, p.agent_id, p.start_timestamp, "
                    "p.end_timestamp FROM passages AS p "
                    "JOIN pending_vectors AS q ON q.passage_ref = p.passage_ref "
                    "WHERE p.text_hash = ?",
                    (text_hash,),
                ).fetchall()
                _insert_vectors(connection, rows, embedding)
            if usage is not None:
                add_spent(connection, usage, characters)
            return True

        return await self.write(store)

    async def clear_obsolete_provisional_skips(self, binding: VectorHeader) -> None:
        """Retry unpinned rejections from a different or unknown binding."""
        binding_key = json.dumps(binding._binding_fields())

        def clear(connection: sqlite3.Connection) -> None:
            if _read_header(connection) is None:
                connection.execute(
                    "DELETE FROM skipped_texts WHERE provisional_binding IS NOT ?", (binding_key,)
                )

        await self.write(clear)

    async def record_skipped(
        self,
        header: VectorHeader | None,
        reasons: Mapping[str, str],
        *,
        at: datetime,
        binding: VectorHeader | None = None,
    ) -> bool:
        """Exclude texts the provider permanently rejected in *header*'s space.

        *reasons* maps each text hash to a stable reason code. They stay
        excluded until the space changes or the vectors are reset. A missing
        header requires the configured *binding* while no space is pinned.
        Pinning the first space clears provisional skips. Returns ``False``,
        recording nothing, when the index left *header*'s space.
        """
        skipped_at = format_canonical_timestamp(at)
        if header is None and binding is None:
            raise PassageIndexError("an unpinned rejection requires its configured binding")
        binding_key = (
            json.dumps(binding._binding_fields())
            if header is None and binding is not None
            else None
        )

        def record(connection: sqlite3.Connection) -> bool:
            if _read_header(connection) != header:
                return False
            connection.executemany(
                "INSERT INTO skipped_texts (text_hash, reason, skipped_at, provisional_binding) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT (text_hash) DO UPDATE SET reason = excluded.reason, "
                "skipped_at = excluded.skipped_at, "
                "provisional_binding = excluded.provisional_binding",
                [
                    (text_hash, reason, skipped_at, binding_key)
                    for text_hash, reason in reasons.items()
                ],
            )
            return True

        return await self.write(record)

    async def mark_completed(self, at: datetime) -> None:
        """Record that a pass left nothing waiting at *at*."""
        completed_at = format_canonical_timestamp(at)

        def mark(connection: sqlite3.Connection) -> None:
            ensure_indexer_state(connection)
            connection.execute(
                "UPDATE indexer_state SET last_completed_at = ? WHERE singleton = 1",
                (completed_at,),
            )

        await self.write(mark)

    async def counts(self) -> IndexCounts:
        """Count the distinct stored Passages by embedding state."""
        return await self.read(_counts)

    async def spent(self) -> IndexSpent:
        """Usage spent on document embedding in the pinned space."""
        return await self.read(read_spent)

    # -- Search ----------------------------------------------------------------------

    async def knn_search(
        self,
        *,
        header: VectorHeader,
        query_vector: Sequence[float],
        limit: int,
        candidates: Candidates,
        since: datetime | None = None,
        until: datetime | None = None,
        excluded_times: tuple[tuple[datetime, datetime], ...] = (),
    ) -> KnnMatches:
        """Return the nearest Passages of the candidates with their reported Session.

        The scope, candidate and time filters all run inside the vec0 KNN, so a
        filtered row never takes one of the nearest slots. Each Passage appears
        once, for the Session its hit is reported for. At most
        :data:`KNN_MAX_K` Passages are ranked.
        """
        if limit <= 0:
            return KnnMatches(())
        if len(query_vector) != header.dimension:
            raise PassageIndexError(
                f"query vector length {len(query_vector)} does not match pinned dimension "
                f"{header.dimension} for model {header.provider_id}/{header.model_id}"
            )

        try:
            return await self.read(
                lambda connection: nearest_passages(
                    connection,
                    embedding=_cosine_blob(query_vector),
                    header=header,
                    limit=limit,
                    max_k=KNN_MAX_K,
                    candidates=candidates,
                    since=since,
                    until=until,
                    excluded_times=excluded_times,
                )
            )
        except _UnrankableVectorsError as error:
            await self.write(error.requeue)
            raise

    async def literal_search(
        self,
        request: RecallSearchRequest,
        candidates: Candidates,
        query: LiteralQuery,
        wanted: int,
    ) -> tuple[list[tuple[StoredPassage, str, float]], str, str]:
        """Read matches, BM25 revision and missing candidates in one transaction."""

        def search(
            connection: sqlite3.Connection,
        ) -> tuple[list[tuple[StoredPassage, str, float]], str, str]:
            revision = connection.execute("SELECT revision FROM passage_rank_revision").fetchone()
            refs = candidate_refs(connection, candidates)
            matches = _matching_passages(connection, request, refs, query, wanted)
            return (
                matches,
                str(revision[0]) if revision else "initial",
                candidates.missing_snapshot(refs),
            )

        return await self.read(search)

    # -- Scopes ------------------------------------------------------------------------

    async def indexed_scopes(self) -> set[tuple[str | None, str]]:
        """Every ``(project_id, agent_id)`` scope with an indexed Session."""

        def select(connection: sqlite3.Connection) -> set[tuple[str | None, str]]:
            return {
                (str(row[0]) or None, str(row[1]))
                for row in connection.execute(
                    "SELECT DISTINCT project_id, agent_id FROM indexed_sessions"
                )
            }

        return await self.read(select)

    async def remove_scope(self, agent_id: str, project_id: str | None) -> None:
        """Evict every Session of one scope and the Passages only they showed."""
        project = stored_scope(project_id)

        def remove(connection: sqlite3.Connection) -> None:
            session_ids = [
                str(row[0])
                for row in connection.execute(
                    "SELECT session_id FROM indexed_sessions WHERE project_id = ? AND agent_id = ?",
                    (project, agent_id),
                )
            ]
            if session_ids:
                delete_sessions(
                    connection, agent_id=agent_id, project=project, session_ids=session_ids
                )

        await self.write(remove)


# -- Bookkeeping -----------------------------------------------------------------------


def _queue_visibility(selection: CatalogSelection | None) -> tuple[str, str]:
    # A new unreadable Session has no ref. A NULL in NOT IN would also
    # suppress healthy Sessions. Avoid view lookups for a current catalog.
    refs = [ref for ref in selection.deferred_refs if ref is not None] if selection else []
    if not refs:
        return "", "[]"
    return (
        """
        AND EXISTS (
          SELECT 1 FROM passage_views AS v WHERE v.passage_ref = q.passage_ref
          AND v.session_ref NOT IN (SELECT value FROM json_each(:deferred))
        )
    """,
        json.dumps(refs),
    )


def _counts(connection: sqlite3.Connection) -> IndexCounts:
    total = int(connection.execute("SELECT COUNT(*) FROM passages").fetchone()[0])
    pending = int(connection.execute("SELECT COUNT(*) FROM pending_vectors").fetchone()[0])
    skipped = int(
        connection.execute(
            "SELECT COUNT(*) FROM pending_vectors AS q "
            "JOIN passages AS p ON p.passage_ref = q.passage_ref "
            "WHERE p.text_hash IN (SELECT text_hash FROM skipped_texts)"
        ).fetchone()[0]
    )
    texts, characters = connection.execute(
        # The expression index supplies the character count without
        # loading Passage text pages. Keep the queue first for sparse backlogs.
        "WITH waiting AS MATERIALIZED ("
        "  SELECT p.text_hash, length(p.text) AS characters FROM pending_vectors AS q "
        "  CROSS JOIN passages AS p INDEXED BY passages_by_ref_hash_length "
        "  ON p.passage_ref = q.passage_ref "
        "  WHERE p.text_hash NOT IN (SELECT text_hash FROM skipped_texts) "
        ") SELECT COUNT(*), COALESCE(SUM(characters), 0) FROM ("
        "  SELECT MAX(characters) AS characters FROM waiting GROUP BY text_hash"
        ")"
    ).fetchone()
    if texts:
        # SQLite length(TEXT) stops at the first NUL. Only read the distinct
        # waiting exceptions, leaving ordinary text pages out of this estimate.
        exceptions = connection.execute(
            "SELECT p.text FROM passages AS p WHERE p.passage_ref IN ("
            "  SELECT MAX(n.passage_ref) FROM passages AS n INDEXED BY passages_with_nul "
            "  CROSS JOIN pending_vectors AS q ON q.passage_ref = n.passage_ref "
            "  WHERE instr(n.text, char(0)) > 0 "
            "  AND n.text_hash NOT IN (SELECT text_hash FROM skipped_texts) GROUP BY n.text_hash"
            ")"
        )
        characters += sum(len(text) - text.index("\0") for (text,) in exceptions)
    return IndexCounts(
        indexed=total - pending,
        waiting=pending - skipped,
        skipped=skipped,
        waiting_texts=int(texts),
        waiting_characters=int(characters),
    )


# -- Values ----------------------------------------------------------------------------


__all__ = [
    "INDEX_DIR_NAME",
    "INDEX_FILE_NAME",
    "INDEX_POLICY",
    "KNN_MAX_K",
    "TRIGRAM_RANKING",
    "IndexCounts",
    "IndexSpent",
    "SpentMeasure",
    "KnnMatches",
    "LiteralQuery",
    "PassageIndex",
    "PassageIndexError",
    "SpaceMovedError",
    "VectorHeader",
    "index_path",
    "literal_query",
    "passage_index_database_spec",
    "space_change_reason",
]
