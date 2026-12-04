"""Disposable full-text indexes: upkeep, rebuild and canonical coverage.

Both indexes are external-content FTS5 tables over views of the entries that
are current in some Session's view (``FTS_MEMBERSHIP_SQL``). Writers keep them
exact with one rule: before a change can end an entry's membership, its rows
are forgotten through the view (which still returns the indexed values); after
the change, the same candidates are indexed again, and the view admits only
those that are still members. A failing index is detached, never allowed to
block a canonical write, and rebuilt in committed batches on the next open.
"""
# ruff: noqa: E501

from __future__ import annotations

import sqlite3
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from typing import TYPE_CHECKING, Any

from core.sessions import _store_values
from core.sessions.errors import FtsHealth
from core.sessions.schema import (
    FTS_COMPLETED_HIGH_WATER_KEY,
    FTS_DEGRADED_REASON_KEY,
    FTS_GENERATION_KEY,
    FTS_MEMBERSHIP_SQL,
    FTS_SQL,
    FTS_SQL_FALLBACK,
    FTS_STALE_KEY,
    FTS_STORAGE_VERSION,
    FTS_STORAGE_VERSION_KEY,
    FTS_TABLE,
    FTS_TARGET_HIGH_WATER_KEY,
    FTS_TRIGRAM_CONTENT_SQL,
    FTS_TRIGRAM_TABLE,
    FTS_TRIGRAM_VIEW,
    FTS_VIEW,
)
from core.sessions.search_content import folded_index_override

if TYPE_CHECKING:
    from core.chat.messages import ChatMessage


# Entry keys one rebuild batch covers before it commits.
_FTS_BATCH_WINDOW = 500
_FTS_REBUILD_THROTTLE_S = 0.01
_FTS_REBUILD_HOOK: Callable[[str, int], None] | None = None

# Both indexes hold the same conversation-text columns.
_COLUMNS = "content, search_text"

_DROP_FTS_STATEMENTS = (
    f"DROP TABLE IF EXISTS {FTS_TRIGRAM_TABLE}",
    f"DROP VIEW IF EXISTS {FTS_TRIGRAM_VIEW}",
    f"DROP TABLE IF EXISTS {FTS_TABLE}",
    f"DROP VIEW IF EXISTS {FTS_VIEW}",
    "DROP TABLE IF EXISTS entries_fts_folded",
)
_DROP_FTS_SCRIPT = "".join(f"{statement};\n" for statement in _DROP_FTS_STATEMENTS)


@contextmanager
def _write_transaction(connection: sqlite3.Connection) -> Iterator[None]:
    """Run the block as one ``BEGIN IMMEDIATE`` transaction on the open hook's writer.

    The kernel hands ``after_open`` its writer outside any transaction, with
    ``isolation_level=None``: a statement outside an explicit ``BEGIN`` commits
    on its own, so a step of several statements needs its own transaction.
    """
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield
        connection.execute("COMMIT")
    except BaseException:
        with suppress(BaseException):
            if connection.in_transaction:
                connection.execute("ROLLBACK")
        raise


def _fts_meta(connection: sqlite3.Connection, key: str) -> str | None:
    row = connection.execute("SELECT value FROM store_meta WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row[0])


def _set_fts_meta(connection: sqlite3.Connection, key: str, value: str) -> None:
    connection.execute("INSERT OR REPLACE INTO store_meta (key, value) VALUES (?, ?)", (key, value))


def _history_high_water(connection: sqlite3.Connection) -> int:
    """The newest entry key ever assigned; AUTOINCREMENT never reuses keys."""
    row = connection.execute("SELECT seq FROM sqlite_sequence WHERE name = 'entries'").fetchone()
    return 0 if row is None else int(row[0])


def _message_is_searchable(message: ChatMessage) -> bool:
    from core.sessions.search_content import message_is_searchable

    return message_is_searchable(message)


def _fts_table_exists(connection: sqlite3.Connection, table: str = FTS_TABLE) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        is not None
    )


def _fts_writable(connection: sqlite3.Connection) -> bool:
    """Whether writers maintain the indexes: they exist and no rebuild is pending."""
    return _fts_table_exists(connection) and _fts_meta(connection, FTS_STALE_KEY) is None


def _drop_fts(connection: sqlite3.Connection) -> None:
    for statement in _DROP_FTS_STATEMENTS:
        connection.execute(statement)


def _project(
    connection: sqlite3.Connection, keys_sql: str, params: Sequence[Any], *, delete: bool
) -> None:
    if not delete:
        # Store only changed non-ASCII text. External-content FTS views and
        # their SQLite integrity checks stay readable without a custom function.
        rows = connection.execute(
            f"SELECT t.entry_key, t.content, t.search_text FROM entry_text AS t "
            f"JOIN entries AS e ON e.entry_key = t.entry_key WHERE t.entry_key IN ({keys_sql}) "
            f"AND {FTS_MEMBERSHIP_SQL} AND (octet_length(t.content) != length(t.content) "
            "OR octet_length(t.search_text) != length(t.search_text))",
            params,
        )
        overrides = (
            (key, folded_index_override(content), folded_index_override(search_text))
            for key, content, search_text in rows
        )
        connection.executemany(
            "INSERT OR REPLACE INTO entries_fts_folded (entry_key, content, search_text) "
            "VALUES (?, ?, ?)",
            (row for row in overrides if row[1] is not None or row[2] is not None),
        )
    command = "'delete', " if delete else ""
    for table, view in ((FTS_TABLE, FTS_VIEW), (FTS_TRIGRAM_TABLE, FTS_TRIGRAM_VIEW)):
        if table == FTS_TRIGRAM_TABLE and not _fts_table_exists(connection, table):
            continue
        projected = connection.execute(
            f"INSERT INTO {table} ({table + ', ' if delete else ''}rowid, {_COLUMNS}) "
            f"SELECT {command}source.entry_key, {_COLUMNS} FROM {view} AS source "
            f"WHERE source.entry_key IN ({keys_sql})",
            params,
        ).rowcount
        if projected:
            _set_fts_meta(connection, f"{table}_rank_revision", uuid.uuid4().hex)

    if delete:
        connection.execute(
            f"DELETE FROM entries_fts_folded WHERE entry_key IN ({keys_sql})", params
        )


def rank_revision(connection: sqlite3.Connection, table: str) -> str | None:
    """The BM25 corpus in this transaction, including a pre-revision index."""
    return _fts_meta(connection, f"{table}_rank_revision") or _fts_meta(
        connection, FTS_GENERATION_KEY
    )


def fts_forget(connection: sqlite3.Connection, keys_sql: str, params: Sequence[Any]) -> None:
    """Remove the index rows of the member entries *keys_sql* selects.

    Call it before the change that may end their membership: the source views
    return an entry's indexed values only while it is still a member.
    """
    if _fts_writable(connection):
        _project(connection, keys_sql, params, delete=True)


def fts_index(connection: sqlite3.Connection, keys_sql: str | None, params: Sequence[Any]) -> None:
    """Index selected members and mark the indexes current after a change."""
    if not _fts_writable(connection):
        return
    if keys_sql is not None:
        _project(connection, keys_sql, params, delete=False)
    high_water = str(_history_high_water(connection))
    connection.execute(
        "INSERT OR REPLACE INTO store_meta (key, value) VALUES (?, ?), (?, ?)",
        (FTS_TARGET_HIGH_WATER_KEY, high_water, FTS_COMPLETED_HIGH_WATER_KEY, high_water),
    )


_KEY_LIST_SQL = "SELECT value FROM json_each(?)"


def fts_forget_keys(connection: sqlite3.Connection, keys: Sequence[int]) -> None:
    if keys:
        fts_forget(connection, _KEY_LIST_SQL, (_store_values._key_list(keys),))


def fts_index_keys(
    connection: sqlite3.Connection, keys: Sequence[int], *, appended: bool = False
) -> None:
    """An append advances coverage even when every new entry is unsearchable."""
    if keys:
        fts_index(connection, _KEY_LIST_SQL, (_store_values._key_list(keys),))
    elif appended:
        fts_index(connection, None, ())


def _fts_coverage_ok(
    connection: sqlite3.Connection, *, verify_internal_index: bool = True
) -> tuple[bool, str | None]:
    if not _fts_table_exists(connection):
        return False, "FTS tables are missing"
    trigram = _fts_table_exists(connection, FTS_TRIGRAM_TABLE)
    # Both indexes share the outer membership test. Walk entries once, and
    # stop as soon as either index disagrees, even on a partial rebuild.
    joins = f"LEFT JOIN {FTS_TABLE}_docsize AS d ON d.id = e.entry_key"
    member = "WHEN d.id IS NULL THEN 'standard'"
    nonmember = "WHEN d.id IS NOT NULL THEN 'standard'"
    tables = [FTS_TABLE]
    if trigram:
        tables.append(FTS_TRIGRAM_TABLE)
        joins += f" LEFT JOIN {FTS_TRIGRAM_TABLE}_docsize AS t ON t.id = e.entry_key"
        member += (
            f" WHEN {FTS_TRIGRAM_CONTENT_SQL} THEN CASE WHEN t.id IS NULL THEN 'trigram' END"
            " WHEN t.id IS NOT NULL THEN 'trigram'"
        )
        nonmember += " WHEN t.id IS NOT NULL THEN 'trigram'"

    reasons = {
        FTS_TABLE: "search index coverage does not match current entries",
        FTS_TRIGRAM_TABLE: "trigram index coverage does not match current conversation entries",
    }
    mismatch = connection.execute(
        f"SELECT CASE WHEN {FTS_MEMBERSHIP_SQL} THEN CASE {member} END "
        f"{nonmember} END AS mismatch FROM entries AS e {joins} "
        "WHERE mismatch IS NOT NULL LIMIT 1"
    ).fetchone()
    if mismatch:
        return False, reasons[FTS_TABLE if mismatch[0] == "standard" else FTS_TRIGRAM_TABLE]
    for table in tables:
        if connection.execute(
            f"SELECT 1 FROM {table}_docsize AS d LEFT JOIN entries AS e ON e.entry_key = d.id "
            "WHERE e.entry_key IS NULL LIMIT 1"
        ).fetchone():
            return False, reasons[table]
    if verify_internal_index:
        try:
            connection.execute(
                f"INSERT INTO {FTS_TABLE} ({FTS_TABLE}, rank) VALUES ('integrity-check', 1)"
            )
            if trigram:
                connection.execute(
                    f"INSERT INTO {FTS_TRIGRAM_TABLE} ({FTS_TRIGRAM_TABLE}, rank) VALUES ('integrity-check', 1)"
                )
        except sqlite3.DatabaseError:
            return False, "FTS index does not match canonical entries"
    return True, None


def _fts_health_from_connection(
    connection: sqlite3.Connection, *, verify_coverage: bool
) -> FtsHealth:
    """Read FTS lifecycle state, optionally proving canonical row coverage.

    The trigram index is optional: SQLite builds without its tokenizer keep
    the standard index only, and search then matches whole tokens there.
    """
    if not _fts_table_exists(connection):
        return FtsHealth(state="unavailable", reason="FTS tables are missing")
    storage_version = _fts_meta(connection, FTS_STORAGE_VERSION_KEY)
    generation = _fts_meta(connection, FTS_GENERATION_KEY)
    target = _fts_meta(connection, FTS_TARGET_HIGH_WATER_KEY)
    completed = _fts_meta(connection, FTS_COMPLETED_HIGH_WATER_KEY)
    stale = _fts_meta(connection, FTS_STALE_KEY)
    reason = _fts_meta(connection, FTS_DEGRADED_REASON_KEY)
    if storage_version != str(FTS_STORAGE_VERSION):
        return FtsHealth(
            state="degraded",
            reason="FTS storage version is missing or unsupported",
            generation=generation,
        )
    if not generation:
        return FtsHealth(state="degraded", reason="FTS rebuild generation is missing")
    try:
        target_value = int(target) if target is not None else -1
        completed_value = int(completed) if completed is not None else -1
    except TypeError, ValueError:
        return FtsHealth(
            state="degraded",
            reason="FTS high-water metadata is malformed",
            generation=generation,
        )
    if target_value < 0 or completed_value < 0 or completed_value > target_value:
        return FtsHealth(
            state="degraded",
            reason="FTS high-water metadata is invalid",
            generation=generation,
            target_high_water=target_value,
            completed_high_water=completed_value,
        )
    coverage_ok = True
    coverage_reason = None
    if verify_coverage:
        coverage_ok, coverage_reason = _fts_coverage_ok(connection, verify_internal_index=False)
    if stale is not None or completed_value != target_value or not coverage_ok:
        rebuilding = stale == "rebuilding" or completed_value != target_value
        return FtsHealth(
            state="rebuilding" if rebuilding else "degraded",
            reason=reason or stale or coverage_reason or "FTS coverage is incomplete",
            generation=generation,
            target_high_water=target_value,
            completed_high_water=completed_value,
        )
    return FtsHealth(
        state="healthy",
        generation=generation,
        target_high_water=target_value,
        completed_high_water=completed_value,
    )


def _fts_rebuild_boundary(stage: str, high_water: int) -> None:
    if _FTS_REBUILD_HOOK is not None:
        _FTS_REBUILD_HOOK(stage, high_water)


def _ensure_fts_schema(connection: sqlite3.Connection) -> None:
    """Create or repair the derived FTS projection without weakening canonical storage.

    Each rebuild step commits whole: replacing the indexes together with the
    rebuild markers, every backfill window with its progress, and the final
    coverage check with clearing the markers. An interruption leaves the last
    committed step, and the next open resumes from it.
    """
    try:
        health = _fts_health_from_connection(connection, verify_coverage=True)
        if health.available:
            return
        if (
            health.state == "rebuilding"
            and _fts_meta(connection, FTS_STORAGE_VERSION_KEY) == str(FTS_STORAGE_VERSION)
            and _fts_table_exists(connection)
        ):
            _backfill_fts(connection)
            if _finish_fts_rebuild(connection):
                return
            # The saved prefix changed while index maintenance was suspended.
            # Newer keys cannot repair it; start one fresh rebuild.
        # One transaction replaces the indexes and records the rebuild markers.
        # executescript commits any pending transaction before it runs, so the
        # transaction opens inside the script and stays open for the markers.
        try:
            connection.executescript(f"BEGIN IMMEDIATE;\n{_DROP_FTS_SCRIPT}{FTS_SQL}")
        except sqlite3.Error:
            with suppress(sqlite3.Error):
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
            connection.executescript(f"BEGIN IMMEDIATE;\n{_DROP_FTS_SCRIPT}{FTS_SQL_FALLBACK}")
        _set_fts_meta(connection, FTS_STORAGE_VERSION_KEY, str(FTS_STORAGE_VERSION))
        _set_fts_meta(connection, FTS_GENERATION_KEY, uuid.uuid4().hex)
        _set_fts_meta(connection, FTS_COMPLETED_HIGH_WATER_KEY, "0")
        _set_fts_meta(connection, FTS_STALE_KEY, "rebuilding")
        _set_fts_meta(connection, FTS_DEGRADED_REASON_KEY, "FTS rebuild in progress")
        target = _history_high_water(connection)
        _set_fts_meta(connection, FTS_TARGET_HIGH_WATER_KEY, str(target))
        if target == 0:
            coverage_ok, coverage_reason = _fts_coverage_ok(connection)
            if not coverage_ok:
                raise sqlite3.DatabaseError(
                    coverage_reason or "empty FTS bootstrap failed its coverage check"
                )
            _set_fts_meta(connection, FTS_DEGRADED_REASON_KEY, "")
            connection.execute("DELETE FROM store_meta WHERE key = ?", (FTS_STALE_KEY,))
            connection.execute("COMMIT")
            return
        connection.execute("COMMIT")
        _backfill_fts(connection)
        _finish_fts_rebuild(connection)
    except sqlite3.Error as exc:
        with suppress(sqlite3.Error):
            if connection.in_transaction:
                connection.execute("ROLLBACK")
        with suppress(sqlite3.Error), _write_transaction(connection):
            _set_fts_meta(connection, FTS_STALE_KEY, "1")
            _set_fts_meta(connection, FTS_DEGRADED_REASON_KEY, f"FTS unavailable: {exc}")
        _store_values._LOGGER.warning("Session FTS unavailable, using canonical scan: %s", exc)


def _backfill_fts(connection: sqlite3.Connection) -> None:
    """Populate both external-content indexes in committed entry-key windows.

    Each window commits its index rows together with its progress markers, so
    an interruption resumes after the last committed window.
    """
    with _write_transaction(connection):
        generation = _fts_meta(connection, FTS_GENERATION_KEY) or uuid.uuid4().hex
        previous = _fts_meta(connection, FTS_COMPLETED_HIGH_WATER_KEY)
        try:
            completed = max(0, int(previous)) if previous is not None else 0
        except ValueError:
            completed = 0
        target = _history_high_water(connection)
        _set_fts_meta(connection, FTS_GENERATION_KEY, generation)
        _set_fts_meta(connection, FTS_TARGET_HIGH_WATER_KEY, str(target))
        _set_fts_meta(connection, FTS_COMPLETED_HIGH_WATER_KEY, str(completed))
    while True:
        # Entries appended meanwhile extend the rebuild.
        target = max(target, _history_high_water(connection))
        if completed >= target:
            return
        batch_max = min(completed + _FTS_BATCH_WINDOW, target)
        with _write_transaction(connection):
            _project(
                connection,
                "SELECT entry_key FROM entries WHERE entry_key > ? AND entry_key <= ?",
                (completed, batch_max),
                delete=False,
            )
            _fts_rebuild_boundary("before_batch_commit", batch_max)
            _set_fts_meta(connection, FTS_TARGET_HIGH_WATER_KEY, str(target))
            _set_fts_meta(connection, FTS_COMPLETED_HIGH_WATER_KEY, str(batch_max))
        completed = batch_max
        _fts_rebuild_boundary("after_batch_commit", batch_max)
        time.sleep(_FTS_REBUILD_THROTTLE_S)


def _finish_fts_rebuild(connection: sqlite3.Connection) -> bool:
    """Clear the rebuild markers only after an explicit coverage check.

    The check and the markers it clears share one transaction, so no write lands
    between them and an interruption leaves the rebuild pending as a whole.
    """
    with _write_transaction(connection):
        coverage_ok, coverage_reason = _fts_coverage_ok(connection)
        if not coverage_ok:
            _set_fts_meta(connection, FTS_STALE_KEY, "1")
            _set_fts_meta(
                connection,
                FTS_DEGRADED_REASON_KEY,
                coverage_reason or "FTS coverage is incomplete",
            )
            return False
        final_target = _history_high_water(connection)
        _set_fts_meta(connection, FTS_TARGET_HIGH_WATER_KEY, str(final_target))
        _set_fts_meta(connection, FTS_COMPLETED_HIGH_WATER_KEY, str(final_target))
        _set_fts_meta(connection, FTS_DEGRADED_REASON_KEY, "")
        _fts_rebuild_boundary("before_stale_clear", final_target)
        connection.execute("DELETE FROM store_meta WHERE key = ?", (FTS_STALE_KEY,))
        return True


def _detach_fts(connection: sqlite3.Connection, reason: str = "FTS write failed") -> None:
    """Mark FTS degraded and drop only the derived index objects."""
    with suppress(sqlite3.Error):
        _set_fts_meta(connection, FTS_STALE_KEY, "1")
        _set_fts_meta(connection, FTS_DEGRADED_REASON_KEY, reason)
        _drop_fts(connection)
    _store_values._LOGGER.warning(
        "Session FTS detached after corruption; canonical writes continue"
    )
