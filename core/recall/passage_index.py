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
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import batched
from pathlib import Path
from typing import Any, cast, override

from core.database import APPLICATION_IDS, DISPOSABLE, DatabaseCorruptError, DatabaseSpec
from core.model_tasks import EmbeddingResult, EmbeddingSpaceIdentity, EmbeddingUsage
from core.recall._index_spend import (
    IndexSpent,
    SpentMeasure,
    add_spent,
    ensure_indexer_state,
    read_spent,
)
from core.recall._passage_catalog import (
    CATALOG_SCHEMA,
    VIEWED_BY_SESSIONS,
    Candidates,
    PassageCatalog,
    StoredPassage,
    candidate_refs,
    delete_sessions,
    fts_overrides,
    passage_columns,
    projection_version,
    refs_parameter,
    reported_sessions,
    stored_passage,
    stored_scope,
    time_bounds,
)
from core.recall.passages import (
    PASSAGE_OVERLAP_CHARS,
    PASSAGE_POLICY_VERSION,
    PASSAGE_TARGET_CHARS,
)
from core.recall.recall import RecallSearchRequest
from core.secrets.agent_secrets import EMPTY_MASKER, SecretMasker
from core.sessions.search_content import LiteralSearchQuery
from core.utils.timestamps import format_canonical_timestamp, parse_canonical_timestamp

INDEX_DIR_NAME = "recall"
INDEX_FILE_NAME = "passage_index.sqlite"
# Bump when the index tables or the meaning of their rows change; the kernel
# discards and rebuilds an index built for another version.
_LAYOUT_VERSION = 1
# sqlite-vec rejects a vec0 KNN query whose ``k`` exceeds this limit.
KNN_MAX_K = 4096
# The Passage construction policy every stored vector was embedded under.
INDEX_POLICY = (
    f"passage-v{PASSAGE_POLICY_VERSION}:target={PASSAGE_TARGET_CHARS}:"
    f"overlap={PASSAGE_OVERLAP_CHARS}"
)

_VECTOR_TABLE = "passage_vectors"
_VECTOR_REUSE_BATCH = 64
_VECTOR_TRIGGER = "passages_drop_vector"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)
_TRIGRAM_TABLE = "passages_fts"
_TOKEN_TABLE = "passages_fts_tokens"
TRIGRAM_RANKING = "bm25_trigram"
_TOKEN_RANKING = "bm25_token"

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


class PassageIndexError(RuntimeError):
    """An index operation was used wrongly; the database itself is intact.

    It is never a SQLite error, so the kernel never takes it for damage.
    """


class SpaceMovedError(PassageIndexError):
    """Another writer changed the pinned space during an embedding operation."""


class _UnrankableVectorsError(PassageIndexError):
    """A legacy stored vector has no cosine distance to a valid query."""

    def __init__(self, generation: str, refs: list[int], query: bytes) -> None:
        super().__init__("stored embeddings returned an undefined cosine distance")
        self.generation = generation
        self.refs = refs
        self.query = query


def _cosine_blob(vector: Sequence[float]) -> bytes:
    # Positive scaling preserves cosine and keeps float32 products in range.
    scale = max(map(abs, vector), default=0.0)
    if not scale or not all(map(math.isfinite, vector)):
        raise PassageIndexError("cosine search requires a finite, nonzero embedding")
    return cast(bytes, _sqlite_vec().serialize_float32([value / scale for value in vector]))


@dataclass(frozen=True)
class VectorHeader:
    """Header row pinning the embedding space that produced the stored vectors."""

    provider_id: str
    model_id: str
    dimension: int
    space_fingerprint: str = ""
    index_policy: str = ""
    # The model the provider reported serving when the space was pinned. It is
    # informational, not identity: a router such as OpenRouter may answer one
    # configured model from several hosts that report different names.
    response_model_id: str = field(default="", compare=False)
    # Physical pin identity for pagination, independent of the embedding space.
    generation: str = field(default="", compare=False)

    @classmethod
    def for_space(cls, identity: EmbeddingSpaceIdentity) -> VectorHeader:
        """The configured space before an embedding revealed its dimension."""
        return cls(
            provider_id=identity.provider_id,
            model_id=identity.model_id,
            dimension=0,
            space_fingerprint=identity.fingerprint,
            index_policy=INDEX_POLICY,
        )

    @classmethod
    def from_result(cls, result: EmbeddingResult) -> VectorHeader:
        """The space one embedding response landed in."""
        return cls(
            provider_id=result.provider_id,
            model_id=result.model_id,
            dimension=result.dimension,
            space_fingerprint=result.space_fingerprint,
            index_policy=INDEX_POLICY,
            response_model_id=result.actual_model_id,
        )

    def same_space(self, other: VectorHeader) -> bool:
        """Same configured space and policy; dimension aside."""
        return self._binding_fields() == other._binding_fields()

    @property
    def supported_dimension(self) -> bool:
        """Whether sqlite-vec accepts this dimension for a vec0 column."""
        return 1 <= self.dimension <= 8192

    def _binding_fields(self) -> tuple[str, str, str, str]:
        return self.provider_id, self.model_id, self.space_fingerprint, self.index_policy


def space_change_reason(stored: VectorHeader | None, header: VectorHeader) -> str:
    """Why pinning *header* over *stored* drops the stored vectors, as a log value."""
    if stored is None:
        return "first"
    if not stored.same_space(header):
        return "binding"
    return "dimension"


@dataclass(frozen=True)
class KnnMatches:
    """The nearest Passages of one KNN query, nearest first.

    ``truncated`` is true when the query asked for more than :data:`KNN_MAX_K`
    rows and the capped query returned a full set: more Passages exist than
    the index can rank.
    """

    matches: tuple[tuple[StoredPassage, str, float], ...]
    truncated: bool = False
    generation: str = ""
    pending: int = 0


@dataclass(frozen=True)
class LiteralQuery:
    """The indexed MATCH arms and ranking label of one literal Passage query."""

    parts: tuple[tuple[str, str], ...]
    ranking: str
    scan_nul: bool = False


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
        # A fork can share a Passage. One actual view of it gives all the windows
        # from this version of the Message, including windows already embedded.
        view = connection.execute(
            "SELECT session_ref FROM passage_views WHERE passage_ref = ? LIMIT 1",
            (row["passage_ref"],),
        ).fetchone()
        if view is None:
            raise DatabaseCorruptError("recall_index: pending Passage has no Session view")
        key = (view[0], row["message_index"], row["start_message_id"], row["source_length"])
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

    async def pending_texts(self, *, limit: int) -> list[tuple[str, str]]:
        """Return up to *limit* distinct ``(text_hash, text)`` still waiting for a vector.

        Newest Passages come first; skipped texts are left out.
        """

        def select(connection: sqlite3.Connection) -> list[tuple[str, str]]:
            # CROSS JOIN keeps the queue first even when SQLite prefers the
            # catalog's text-hash index for GROUP BY. Sort only identifiers and
            # timestamps; carrying every text through that sort makes a full
            # rebuild expensive. MAX picks the newest row's bare passage_ref.
            rows = connection.execute(
                """
                WITH next_texts AS MATERIALIZED (
                    SELECT p.text_hash, p.passage_ref, MAX(p.end_timestamp) AS newest
                    FROM pending_vectors AS q
                    CROSS JOIN passages AS p ON p.passage_ref = q.passage_ref
                    WHERE p.text_hash NOT IN (SELECT text_hash FROM skipped_texts)
                    GROUP BY p.text_hash
                    ORDER BY newest DESC, p.text_hash
                    LIMIT ?
                )
                SELECT n.text_hash, p.text, p.start_offset, p.source_length, p.message_index,
                       p.start_message_id, p.passage_ref FROM next_texts AS n
                JOIN passages AS p ON p.passage_ref = n.passage_ref
                ORDER BY n.newest DESC, n.text_hash
                """,
                (limit,),
            ).fetchall()
            masker = self._secret_masker()
            if not masker:
                return [(row["text_hash"], row["text"]) for row in rows]
            return _masked_embedding_texts(connection, rows, masker)

        return await self.read(select)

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

        def search(connection: sqlite3.Connection) -> KnnMatches:
            embedding = _cosine_blob(query_vector)
            pinned = _read_header(connection)
            if pinned is None or pinned != header:
                raise PassageIndexError(
                    "the pinned embedding space is missing or differs from the requested one"
                )
            refs = candidate_refs(connection, candidates)
            if not refs:
                return KnnMatches((), generation=pinned.generation)
            clauses = [
                "embedding MATCH ?",
                "k = ?",
                "scope_key = ?",
                f"rowid IN ({VIEWED_BY_SESSIONS})",
            ]
            parameters: list[object] = [
                _scope_key(candidates.project, candidates.agent_id),
                refs_parameter(refs),
            ]
            if since is not None:
                clauses.append("end_timestamp >= ?")
                parameters.append(_datetime_micros(since))
            if until is not None:
                clauses.append("start_timestamp <= ?")
                parameters.append(_datetime_micros(until))
            sql = f"""
                WITH knn AS (
                  SELECT rowid, distance FROM {_VECTOR_TABLE}
                  WHERE {" AND ".join(clauses)}
                )
                SELECT {passage_columns("p")}, knn.distance
                FROM knn JOIN passages AS p ON p.passage_ref = knn.rowid
                ORDER BY knn.distance, p.passage_id, p.passage_ref
            """
            k = min(limit + 1, KNN_MAX_K)
            try:
                while True:
                    rows = connection.execute(sql, (embedding, k, *parameters)).fetchall()
                    invalid = [
                        int(row["passage_ref"])
                        for row in rows
                        if row["distance"] is None or not math.isfinite(row["distance"])
                    ]
                    if invalid:
                        raise _UnrankableVectorsError(pinned.generation, invalid, embedding)
                    # vec0 can cut an equal-distance group before our tie-break.
                    # Expand only if this page ends inside such a group.
                    if (
                        k == KNN_MAX_K
                        or len(rows) < k
                        or rows[limit - 1]["distance"] != rows[-1]["distance"]
                    ):
                        break
                    k = min(k * 2, KNN_MAX_K)
            except sqlite3.OperationalError as error:
                if _is_knn_parameter_error(error):
                    raise PassageIndexError(f"invalid KNN query: {error}") from None
                raise
            rows = rows[:limit]
            reported = reported_sessions(
                connection, [int(row["passage_ref"]) for row in rows], refs
            )
            return KnnMatches(
                tuple(
                    (stored_passage(row), reported[int(row["passage_ref"])], float(row["distance"]))
                    for row in rows
                ),
                truncated=limit > KNN_MAX_K and len(rows) >= KNN_MAX_K,
                generation=pinned.generation,
                pending=_count_pending(connection, refs, since, until),
            )

        try:
            return await self.read(search)
        except _UnrankableVectorsError as error:
            # Older versions admitted zero vectors. Requeue only affected rows
            # still invalid under the same pin; another search may have fixed them.
            generation, refs, embedding = error.generation, error.refs, error.query

            def requeue(connection: sqlite3.Connection) -> None:
                current = _read_header(connection)
                if current is None or current.generation != generation:
                    return
                for ref in refs:
                    row = connection.execute(
                        f"SELECT vec_distance_cosine(embedding, ?) FROM {_VECTOR_TABLE} "
                        "WHERE rowid = ?",
                        (embedding, ref),
                    ).fetchone()
                    if row is None or (row[0] is not None and math.isfinite(row[0])):
                        continue
                    connection.execute(f"DELETE FROM {_VECTOR_TABLE} WHERE rowid = ?", (ref,))
                    connection.execute(
                        "INSERT INTO pending_vectors (passage_ref) VALUES (?)", (ref,)
                    )

            await self.write(requeue)
            raise

    async def literal_search(
        self,
        request: RecallSearchRequest,
        candidates: Candidates,
        query: LiteralQuery,
        wanted: int,
    ) -> tuple[list[tuple[StoredPassage, str, float]], str]:
        """Read the literal matches and their BM25 corpus in one transaction."""

        def search(
            connection: sqlite3.Connection,
        ) -> tuple[list[tuple[StoredPassage, str, float]], str]:
            revision = connection.execute("SELECT revision FROM passage_rank_revision").fetchone()
            matches = _matching_passages(connection, request, candidates, query, wanted)
            return matches, str(revision[0]) if revision else "initial"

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


# -- Literal search ------------------------------------------------------------------


def literal_query(request: RecallSearchRequest) -> LiteralQuery | None:
    """Select the word and substring index expressions required by the query."""
    literal = LiteralSearchQuery(request.query, request.match_mode)
    # FTS5 terminates MATCH expressions at a NUL, even inside a quoted term.
    # Only any_term can also match Passages without a NUL via the other terms.
    scan_nul = "\0" in request.query
    if scan_nul:
        terms = [term for term in literal.values if "\0" not in term]
        if request.match_mode != "any_term" or not terms:
            return LiteralQuery((), "substring_scan_newest", scan_nul=True)
        literal = LiteralSearchQuery(" ".join(terms), request.match_mode)
    parts = literal.index_expressions(_TOKEN_TABLE, _TRIGRAM_TABLE)
    if not parts:
        return LiteralQuery((), "substring_scan_newest") if literal.compact else None
    ranking = TRIGRAM_RANKING if parts[0][0] == _TRIGRAM_TABLE else _TOKEN_RANKING
    return LiteralQuery(parts, ranking, scan_nul=scan_nul)


def _matching_passages(
    connection: sqlite3.Connection,
    request: RecallSearchRequest,
    candidates: Candidates,
    query: LiteralQuery,
    wanted: int,
) -> list[tuple[StoredPassage, str, float]]:
    """Return up to *wanted* ranked Passages whose text matches the query literally.

    FTS supplies candidates in rank order; a token-index candidate matches
    whole tokens only (``C#`` is the token ``c``), so each candidate is checked
    before it counts and pages stay full. Each Passage carries the candidate
    Session it is reported for.
    """

    refs = candidate_refs(connection, candidates)
    if not refs:
        return []
    bounds, bound_parameters = time_bounds("p", request.since, request.until)
    selects = []
    parameters: list[Any] = []
    scope = [f"p.passage_ref IN ({VIEWED_BY_SESSIONS})", *bounds]
    if query.scan_nul or not query.parts:
        # A scan covers alternatives that have no FTS anchor. Only restrict
        # it to NUL-bearing rows when every unindexed match requires a NUL.
        nul_filter = " AND instr(p.text, char(0)) > 0" if query.scan_nul else ""
        selects.append(
            "SELECT p.passage_ref, 0.0 AS score FROM passages AS p "
            f"WHERE {' AND '.join(scope)}{nul_filter}"
        )
        parameters.extend((refs_parameter(refs), *bound_parameters))
    for table, expression in query.parts:
        conditions = [f"{table} MATCH ?", *scope]
        selects.append(
            f"SELECT p.passage_ref, bm25({table}) AS score FROM {table} "
            f"JOIN passages AS p ON p.passage_ref = {table}.rowid WHERE {' AND '.join(conditions)}"
        )
        parameters.extend((expression, refs_parameter(refs), *bound_parameters))
    ranking = "SELECT passage_ref, score AS rank FROM arms"
    if len(selects) > 1:
        ranking = "SELECT passage_ref, SUM(score) AS rank FROM arms GROUP BY passage_ref"
        if request.match_mode != "any_term":
            ranking += " HAVING count(*) = 2"
    # Keep complete texts out of SQLite's sort for broad queries. Both the
    # ranking and the point reads below share the same read transaction.
    sql = f"""
        WITH arms AS MATERIALIZED ({" UNION ALL ".join(selects)}), ranked AS ({ranking})
        SELECT p.passage_ref, ranked.rank FROM ranked
        JOIN passages AS p ON p.passage_ref = ranked.passage_ref
        ORDER BY ranked.rank, p.start_timestamp DESC, p.passage_id ASC, p.passage_ref ASC
    """
    lookup = f"SELECT {passage_columns('p')} FROM passages AS p WHERE p.passage_ref = ?"
    matched: list[tuple[StoredPassage, float]] = []
    literal = LiteralSearchQuery(request.query, request.match_mode)
    with closing(connection.execute(sql, parameters)) as cursor:
        for passage_ref, rank in cursor:
            # A scan or a short token can reject many candidates. Decode
            # the remaining source metadata only for confirmed hits.
            text, left, right = connection.execute(
                "SELECT text, starts_inside_word, ends_inside_word FROM passages "
                "WHERE passage_ref = ?",
                (passage_ref,),
            ).fetchone()
            if literal.matches(
                str(text),
                whole_short_terms=True,
                word_cuts=(bool(left), bool(right)),
            ):
                row = connection.execute(lookup, (passage_ref,)).fetchone()
                matched.append((stored_passage(row), float(rank)))
                if len(matched) >= wanted:
                    break
    reported = reported_sessions(connection, [passage.passage_ref for passage, _ in matched], refs)
    return [(passage, reported[passage.passage_ref], rank) for passage, rank in matched]


# -- Vector rows ---------------------------------------------------------------------


def _count_pending(
    connection: sqlite3.Connection,
    refs: Mapping[int, Any],
    since: datetime | None,
    until: datetime | None,
) -> int:
    if not refs:
        return 0
    conditions = [
        f"q.passage_ref IN ({VIEWED_BY_SESSIONS})",
        "p.text_hash NOT IN (SELECT text_hash FROM skipped_texts)",
    ]
    bounds, bound_parameters = time_bounds("p", since, until)
    conditions.extend(bounds)
    row = connection.execute(
        # In a fully indexed store no candidate view needs to be enumerated.
        "SELECT CASE WHEN EXISTS(SELECT 1 FROM pending_vectors) THEN ("
        "SELECT COUNT(*) FROM pending_vectors AS q "
        "JOIN passages AS p ON p.passage_ref = q.passage_ref "
        f"WHERE {' AND '.join(conditions)}) ELSE 0 END",
        (refs_parameter(refs), *bound_parameters),
    ).fetchone()
    return int(row[0])


def _read_header(connection: sqlite3.Connection) -> VectorHeader | None:
    row = connection.execute(
        "SELECT provider_id, model_id, response_model_id, space_fingerprint, index_policy, "
        "dimension, generation FROM store_header WHERE singleton = 1"
    ).fetchone()
    if row is None:
        return None
    return VectorHeader(
        provider_id=str(row["provider_id"]),
        model_id=str(row["model_id"]),
        response_model_id=str(row["response_model_id"]),
        dimension=int(row["dimension"]),
        space_fingerprint=str(row["space_fingerprint"]),
        index_policy=str(row["index_policy"]),
        generation=str(row["generation"]),
    )


def _read_pinned_header(connection: sqlite3.Connection) -> VectorHeader | None:
    header = _read_header(connection)
    if header is not None and (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (_VECTOR_TABLE,)
        ).fetchone()
        is None
    ):
        raise DatabaseCorruptError("recall_index: the vector table of the pinned space is missing")
    return header


def _drop_vectors(connection: sqlite3.Connection) -> None:
    """Remove the vector table, the pinned space and its bookkeeping; queue everything."""
    connection.execute(f"DROP TRIGGER IF EXISTS {_VECTOR_TRIGGER}")
    connection.execute(f"DROP TABLE IF EXISTS {_VECTOR_TABLE}")
    connection.execute("DELETE FROM store_header")
    connection.execute("DELETE FROM skipped_texts")
    connection.execute("DELETE FROM indexer_state")
    connection.execute(
        "INSERT OR IGNORE INTO pending_vectors (passage_ref) SELECT passage_ref FROM passages"
    )


def _use_space(connection: sqlite3.Connection, header: VectorHeader) -> bool:
    # A vec0 constructor rejection would be mistaken for index damage.
    if not header.supported_dimension:
        raise PassageIndexError(f"unsupported embedding dimension: {header.dimension}")
    if _read_header(connection) == header:
        return False
    _drop_vectors(connection)
    connection.execute(
        "INSERT INTO store_header (singleton, provider_id, model_id, response_model_id, "
        "space_fingerprint, index_policy, dimension, generation) "
        "VALUES (1, ?, ?, ?, ?, ?, ?, lower(hex(randomblob(16))))",
        (
            header.provider_id,
            header.model_id,
            header.response_model_id,
            header.space_fingerprint,
            header.index_policy,
            header.dimension,
        ),
    )
    # vec0 needs a fixed dimension at creation; the space pins it.
    connection.execute(
        f"""
        CREATE VIRTUAL TABLE {_VECTOR_TABLE} USING vec0(
          scope_key TEXT partition key,
          start_timestamp INTEGER,
          end_timestamp INTEGER,
          embedding float[{header.dimension}] distance_metric=cosine
        )
        """
    )
    _create_vector_trigger(connection)
    return True


def _create_vector_trigger(connection: sqlite3.Connection) -> None:
    # vec0 resolves only ``rowid = ?`` as a point lookup.
    connection.execute(
        f"""
        CREATE TRIGGER {_VECTOR_TRIGGER} AFTER DELETE ON passages BEGIN
          DELETE FROM {_VECTOR_TABLE} WHERE rowid = old.passage_ref;
        END
        """
    )


def _insert_vectors(
    connection: sqlite3.Connection, rows: Sequence[sqlite3.Row], embedding: bytes
) -> None:
    for row in rows:
        passage_ref = int(row["passage_ref"])
        connection.execute(
            f"INSERT INTO {_VECTOR_TABLE} (rowid, scope_key, start_timestamp, end_timestamp, "
            "embedding) VALUES (?, ?, ?, ?, ?)",
            (
                passage_ref,
                _scope_key(str(row["project_id"]), str(row["agent_id"])),
                _timestamp_micros(row["start_timestamp"], passage_ref),
                _timestamp_micros(row["end_timestamp"], passage_ref),
                embedding,
            ),
        )
        connection.execute("DELETE FROM pending_vectors WHERE passage_ref = ?", (passage_ref,))


def _is_knn_parameter_error(error: sqlite3.OperationalError) -> bool:
    """sqlite-vec rejected the KNN query's ``k``, not the database."""
    return "k value in knn quer" in str(error).lower()


# -- Bookkeeping -----------------------------------------------------------------------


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


def _scope_key(project: str, agent_id: str) -> str:
    return f"{project}\0{agent_id}"


def _timestamp_micros(value: object, passage_ref: int) -> int:
    """A stored Passage timestamp as microseconds since the epoch.

    Passages carry the Session's canonical timestamps, so any other value means
    the projection cannot be trusted and is rebuilt.
    """
    try:
        parsed = parse_canonical_timestamp(value if isinstance(value, str) else "")
    except ValueError as error:
        raise DatabaseCorruptError(
            f"recall_index: Passage {passage_ref} has a non-canonical timestamp {value!r}"
        ) from error
    return _datetime_micros(parsed)


def _datetime_micros(value: datetime) -> int:
    """An aware *value* as whole microseconds since the epoch."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must include timezone information")
    return (value - _EPOCH) // _MICROSECOND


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
