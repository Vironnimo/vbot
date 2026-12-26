"""Shared FTS tokenization inputs and opt-in position checks for Session search."""

from __future__ import annotations

import hashlib
import sqlite3
import struct
from collections.abc import Iterable
from contextlib import closing
from itertools import zip_longest

from core.database.disposable import projection_failure
from core.database.errors import DatabaseCorruptError, DatabaseUnavailableError
from core.sessions.schema import FTS_TABLE, FTS_TRIGRAM_TABLE
from core.sessions.search_content import index_spellings

INDEX_TOKENIZERS = ((FTS_TABLE, "ascii"), (FTS_TRIGRAM_TABLE, "trigram"))
_COLUMN_NUMBER = {"content": 0, "search_text": 1}
_POSITION = struct.Struct("!qBq")
_CHECKSUM_MASK = (1 << 256) - 1

type SearchDocument = tuple[int, str | None, str | None, bool]
type _Payload = tuple[int, str | None, str | None]


def index_payloads(
    key: int, content: str | None, search_text: str | None
) -> tuple[_Payload, _Payload]:
    """Keep production and verification inputs identical for both indexes."""
    body, words = index_spellings(content) if content is not None else (None, None)
    blocks, block_words = index_spellings(search_text) if search_text is not None else (None, None)
    return (key, words, block_words), (key, body, blocks)


def _postings(connection: sqlite3.Connection, vocabulary: str) -> tuple[int, int] | None:
    """Count and hash the multiset of indexed terms, rowids, columns and positions."""
    count = 0
    checksum = 0
    # SQLite can enumerate the full index in one pass. Sum fixed-width SHA-256
    # values instead of sorting postings or assuming order within a vocabulary term.
    with closing(connection.execute(f"SELECT term, doc, col, offset FROM {vocabulary}")) as rows:
        for term, rowid, column, offset in rows:
            number = _COLUMN_NUMBER.get(column)
            if number is None or offset is None:
                return None
            token = term.encode("utf-8") + _POSITION.pack(rowid, number, offset)
            checksum = (checksum + int.from_bytes(hashlib.sha256(token).digest())) & _CHECKSUM_MASK
            count += 1
    return count, checksum


def rank_totals_digest(connection: sqlite3.Connection, table: str) -> str:
    """Hash SQLite's documented FTS5 averages record for this native index."""
    row = connection.execute(f"SELECT block FROM main.{table}_data WHERE id = 1").fetchone()
    if row is None or not isinstance(row[0], bytes):
        raise DatabaseCorruptError("Session search rank totals are missing or invalid")
    return hashlib.sha256(row[0]).hexdigest()


def _same_document_sizes(connection: sqlite3.Connection, table: str) -> bool:
    # Exclude contentless-delete origin IDs, which describe segment history.
    with (
        closing(
            connection.execute(f"SELECT id, sz FROM main.{table}_docsize ORDER BY id")
        ) as actual,
        closing(
            connection.execute(f"SELECT id, sz FROM temp.expected_{table}_docsize ORDER BY id")
        ) as expected,
    ):
        return all(left == right for left, right in zip_longest(actual, expected))


def verify_postings(
    connection: sqlite3.Connection,
    documents: Iterable[SearchDocument],
    *,
    has_trigram: bool,
    standard_rank_totals: str | None,
    trigram_rank_totals: str | None,
) -> bool:
    """Use the stock tokenizers to check actual postings of a read-only sidecar.

    The caller holds consistent canonical and index read transactions. SQLite
    puts the contentless reference indexes in its private file-backed TEMP
    database, which disappears when the caller closes this connection.
    """
    tables = INDEX_TOKENIZERS if has_trigram else INDEX_TOKENIZERS[:1]
    # Contentless-delete aggregates can retain deleted contributions. The native
    # value captured when that ranking revision published is the reference.
    try:
        if rank_totals_digest(connection, FTS_TABLE) != standard_rank_totals or (
            has_trigram and rank_totals_digest(connection, FTS_TRIGRAM_TABLE) != trigram_rank_totals
        ):
            return False
    except DatabaseCorruptError:
        return False

    connection.execute("PRAGMA temp_store = FILE")
    for table, tokenizer in tables:
        connection.execute(
            f"CREATE VIRTUAL TABLE temp.expected_{table} USING "
            f"fts5(content, search_text, content='', tokenize='{tokenizer}')"
        )
        connection.execute(
            f"CREATE VIRTUAL TABLE temp.expected_vocab_{table} "
            f"USING fts5vocab(temp, expected_{table}, instance)"
        )
        connection.execute(
            f"CREATE VIRTUAL TABLE temp.actual_vocab_{table} "
            f"USING fts5vocab(main, {table}, instance)"
        )
    for key, content, search_text, trigram in documents:
        tokens, trigrams = index_payloads(key, content, search_text)
        connection.execute(
            f"INSERT INTO temp.expected_{FTS_TABLE} (rowid, content, search_text) VALUES (?, ?, ?)",
            tokens,
        )
        if has_trigram and trigram:
            connection.execute(
                f"INSERT INTO temp.expected_{FTS_TRIGRAM_TABLE} (rowid, content, search_text) "
                "VALUES (?, ?, ?)",
                trigrams,
            )
    for table, _tokenizer in tables:
        if not _same_document_sizes(connection, table):
            return False
        expected = _postings(connection, f"temp.expected_vocab_{table}")
        if expected is None:
            raise DatabaseUnavailableError("the temporary Session search reference is incomplete")
        try:
            actual = _postings(connection, f"temp.actual_vocab_{table}")
        except sqlite3.Error as exc:
            if projection_failure(exc) != "rebuild":
                raise
            return False
        if actual != expected:
            return False
    return True
