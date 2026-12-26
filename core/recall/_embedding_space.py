"""Pin the vector space and maintain its vec0 rows and timestamps."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from core.database import DatabaseCorruptError
from core.model_tasks import EmbeddingResult, EmbeddingSpaceIdentity
from core.recall.passages import (
    PASSAGE_OVERLAP_CHARS,
    PASSAGE_POLICY_VERSION,
    PASSAGE_TARGET_CHARS,
)
from core.utils.timestamps import parse_canonical_timestamp

# The Passage construction policy every stored vector was embedded under.
INDEX_POLICY = (
    f"passage-v{PASSAGE_POLICY_VERSION}:target={PASSAGE_TARGET_CHARS}:"
    f"overlap={PASSAGE_OVERLAP_CHARS}"
)

_VECTOR_TABLE = "passage_vectors"
_VECTOR_TRIGGER = "passages_drop_vector"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)


class PassageIndexError(RuntimeError):
    """An index operation was used wrongly; the database itself is intact.

    It is never a SQLite error, so the kernel never takes it for damage.
    """


class SpaceMovedError(PassageIndexError):
    """Another writer changed the pinned space during an embedding operation."""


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
