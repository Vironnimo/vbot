"""Return unused Session pages in short, low-priority transactions."""

from __future__ import annotations

import asyncio
import sqlite3
from typing import TYPE_CHECKING

from core.database import DatabaseUnavailableError, is_wal_reset_vulnerable
from core.database.space import passive_checkpoint
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.database import Database

_LOGGER = get_logger("sessions.space")
_IDLE_SECONDS = 60.0
_BETWEEN_BATCHES_SECONDS = 0.5
_WRITER_PATIENCE_SECONDS = 0.05
_BATCH_BYTES = 1024**2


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
