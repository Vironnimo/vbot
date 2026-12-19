"""Return unused Session pages in short, low-priority transactions."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from bisect import bisect_right
from pathlib import Path
from typing import TYPE_CHECKING

from core.database import DatabaseUnavailableError, is_wal_reset_vulnerable
from core.database.space import (
    compaction_needed,
    compaction_needed_on_disk,
    compaction_pending,
    passive_checkpoint,
)
from core.database.spec import SPACE_COMPACTION_VERSION_KEY
from core.utils.atomic import atomic_write_bytes
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.database import Database

_LOGGER = get_logger("sessions.space")
_IDLE_SECONDS = 60.0
_BETWEEN_BATCHES_SECONDS = 0.5
_WRITER_PATIENCE_SECONDS = 0.05
_BATCH_BYTES = 1024**2
_COMPACTION_STATUS_BYTES = 4096


def update_compaction_needed(connection: sqlite3.Connection) -> bool:
    if not compaction_needed(connection):
        return False
    if (
        compaction_pending(connection)
        or connection.execute("PRAGMA auto_vacuum").fetchone()[0] != 2
    ):
        return True
    if connection.execute(
        "SELECT 1 FROM kernel_meta WHERE key = ?", (SPACE_COMPACTION_VERSION_KEY,)
    ).fetchone():
        return True
    # Before activation tracked it, this combination came from creating a
    # current database or completing the one-time manual conversion. Startup
    # alone did not set incremental mode or remove the former embedded index.
    migrations = connection.execute(
        "SELECT COUNT(*) FROM kernel_migrations WHERE name IN "
        "('sessions.0029_zstd_payloads', 'sessions.0030_external_search_index')"
    ).fetchone()[0]
    legacy_search = connection.execute(
        "SELECT 1 FROM sqlite_schema WHERE name IN "
        "('entries_fts', 'entries_fts_trigram', 'entries_fts_folded') LIMIT 1"
    ).fetchone()
    return migrations != 2 or legacy_search is not None


def update_compaction_needed_on_disk(data_dir: Path) -> bool:
    """Inspect Session SQLite metadata without opening the database for writing."""
    return compaction_needed_on_disk(data_dir / "sessions.db", update_compaction_needed)


def _update_compaction_path(data_dir: Path) -> Path:
    return data_dir / "runtime" / "session-compaction.json"


def record_update_compaction(data_dir: Path, operation_id: str, message: str) -> None:
    """Keep the last activation's outcome outside the data it may roll back."""

    def encode(text: str) -> bytes:
        return json.dumps(
            {"operation_id": operation_id, "message": text}, ensure_ascii=False
        ).encode()

    encoded = encode(message)
    if len(encoded) > _COMPACTION_STATUS_BYTES:
        # Budget the JSON escapes and UTF-8 bytes, but cut only between characters.
        length = (
            bisect_right(
                range(min(len(message), _COMPACTION_STATUS_BYTES) + 1),
                _COMPACTION_STATUS_BYTES,
                key=lambda n: len(encode(message[:n] + "…")),
            )
            - 1
        )
        if length < 0:
            raise OSError("Session compaction operation id exceeds the status size limit")
        encoded = encode(message[:length] + "…")
    atomic_write_bytes(_update_compaction_path(data_dir), encoded + b"\n")


def last_update_compaction(data_dir: Path, operation_id: str | None = None) -> str | None:
    """Read the last outcome, optionally scoped to the operation reporting it."""
    try:
        with _update_compaction_path(data_dir).open("rb") as stream:
            value = json.loads(stream.read(_COMPACTION_STATUS_BYTES))
    except OSError, ValueError, RecursionError:
        return None
    if not isinstance(value, dict) or (
        operation_id is not None and value.get("operation_id") != operation_id
    ):
        return None
    message = value.get("message")
    return message if isinstance(message, str) else None


def clear_update_compaction(data_dir: Path, operation_id: str | None = None) -> None:
    """Drop the status of an update whose Session storage was superseded."""
    if operation_id is not None and last_update_compaction(data_dir, operation_id) is None:
        return
    try:
        _update_compaction_path(data_dir).unlink(missing_ok=True)
    except OSError:
        _LOGGER.warning("Could not clear Session database compaction status", exc_info=True)


async def reclaim_session_space(database: Database) -> None:
    """Poll cheaply and yield both the writer and the Event Loop between batches."""
    delay = _IDLE_SECONDS
    checkpoint = False
    while True:
        await asyncio.sleep(delay)
        delay = _IDLE_SECONDS
        try:
            reclaimed, more = await reclaim_session_space_batch(database)
            checkpoint = checkpoint or reclaimed > 0
            if more:
                delay = _BETWEEN_BATCHES_SECONDS
            elif checkpoint:
                # The WAL normally checkpoints itself during a series of batches.
                # Finish the last one and retry when a reader kept an older view.
                if is_wal_reset_vulnerable(sqlite3.sqlite_version_info):
                    await database.run_async(database.checkpoint)
                    checkpoint = False
                else:
                    checkpoint = not await database.run_async(passive_checkpoint, database.path)
        except DatabaseUnavailableError:
            # Busy databases get another chance on the next ordinary poll.
            continue
        except Exception:
            _LOGGER.exception("Session database page reclamation failed")


async def reclaim_session_space_batch(database: Database) -> tuple[int, bool]:
    """Reclaim at most one batch, returning pages reclaimed and whether more remain."""
    spare = await database.read_async(_reclaimable_pages, patience_s=_WRITER_PATIENCE_SECONDS)
    if not spare:
        return 0, False
    return await database.write_async(_reclaim, patience_s=_WRITER_PATIENCE_SECONDS)


def _reclaimable_pages(connection: sqlite3.Connection) -> int:
    if int(connection.execute("PRAGMA auto_vacuum").fetchone()[0]) != 2:
        return 0
    return int(connection.execute("PRAGMA freelist_count").fetchone()[0])


def _reclaim(connection: sqlite3.Connection) -> tuple[int, bool]:
    page_size = int(connection.execute("PRAGMA page_size").fetchone()[0])
    batch = max(1, _BATCH_BYTES // page_size)
    before = int(connection.execute("PRAGMA freelist_count").fetchone()[0])
    # SQLite produces a result row per step. Consume every row in the batch.
    connection.execute(f"PRAGMA incremental_vacuum({batch})").fetchall()
    after = int(connection.execute("PRAGMA freelist_count").fetchone()[0])
    reclaimed = before - after
    return reclaimed, reclaimed > 0 and after > 0
