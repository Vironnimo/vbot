"""Reading many rows in one interpreter step."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from typing import Any


def read_rows_at_once(
    connection: sqlite3.Connection, columns: Sequence[str], sql: str, params: Sequence[Any] = ()
) -> list[dict[str, Any]]:
    """Run the query ``sql`` and return its rows, in its order, as dicts.

    ``sqlite3`` releases the GIL for every row it steps to and has to win it back
    each time. Beside a busy Event Loop or other readers, a read of hundreds of
    rows therefore waits hundreds of times. Here SQLite collects the whole result
    in one step, so the thread waits once.

    Use it for hot reads that can return hundreds of short rows, not for message
    bodies: the result exists twice while it is decoded. ``columns`` names every
    result column in order; each must be an SQL identifier and hold text, a
    number or NULL, since JSON carries no BLOB.
    """
    expressions = ", ".join(columns)
    if sqlite3.sqlite_version_info < (3, 53, 4):
        # The Linux runtime (3.53.1) rounds REALs to 15 digits in json_array.
        # Use 17 for round trips, ! to keep 1.0 a float and 0 for JSON-safe infinity.
        # LIMIT -1 prevents flattening into the aggregate, so the type check
        # and the value share one evaluation of each source expression.
        sql = f"SELECT {expressions} FROM ({sql}) LIMIT -1"
        expressions = ", ".join(
            f"CASE typeof({name}) WHEN 'real' THEN json(printf('%!0.17g', {name})) ELSE {name} END"
            for name in columns
        )
    row = connection.execute(
        f"SELECT json_group_array(json_array({expressions})) FROM ({sql})", tuple(params)
    ).fetchone()
    return [dict(zip(columns, values, strict=True)) for values in json.loads(row[0])]
