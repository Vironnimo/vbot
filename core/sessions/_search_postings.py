"""Shared FTS tokenization inputs and opt-in position checks for Session search."""

from __future__ import annotations

import hashlib
import re
import sqlite3
import struct
from collections.abc import Iterable
from contextlib import closing

from core.database.disposable import projection_failure
from core.database.errors import DatabaseUnavailableError
from core.sessions.schema import FTS_TABLE, FTS_TRIGRAM_TABLE

INDEX_TOKENIZERS = ((FTS_TABLE, "unicode61"), (FTS_TRIGRAM_TABLE, "trigram"))
_NON_ASCII_RUN = re.compile(r"[^\x00-\x7f]+")
_COLUMN_NUMBER = {"content": 0, "search_text": 1}
_POSITION = struct.Struct("!qBq")
_CHECKSUM_MASK = (1 << 256) - 1

type SearchDocument = tuple[int, str | None, str | None, bool]


def index_text(text: str | None) -> str | None:
    """Fold Unicode runs only where SQLite's own tokenizer needs the override."""
    if (
        text is not None
        and not text.isascii()
        and any(
            (part := match.group()).casefold() != part for match in _NON_ASCII_RUN.finditer(text)
        )
    ):
        return text.casefold()
    return text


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


def verify_postings(
    connection: sqlite3.Connection, documents: Iterable[SearchDocument], *, has_trigram: bool
) -> bool:
    """Use the stock tokenizers to check actual postings of a read-only sidecar.

    The caller holds consistent canonical and index read transactions. SQLite
    puts the contentless reference indexes in its private file-backed TEMP
    database, which disappears when the caller closes this connection.
    """
    connection.execute("PRAGMA temp_store = FILE")
    tables = INDEX_TOKENIZERS if has_trigram else INDEX_TOKENIZERS[:1]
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
        payload = key, index_text(content), index_text(search_text)
        connection.execute(
            f"INSERT INTO temp.expected_{FTS_TABLE} (rowid, content, search_text) VALUES (?, ?, ?)",
            payload,
        )
        if has_trigram and trigram:
            connection.execute(
                f"INSERT INTO temp.expected_{FTS_TRIGRAM_TABLE} (rowid, content, search_text) "
                "VALUES (?, ?, ?)",
                payload,
            )
    for table, _tokenizer in tables:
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
